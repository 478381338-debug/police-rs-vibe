#!/usr/bin/env python
"""Windows 开机增量同步：拉取已发布轻量版本、校验落盘、提交 ACK。

用法（由计划任务调用）：
  python scripts/yantai_sync_pull.py --base-url https://sync.example.gov.cn \
      --channel yantai-core --root D:\\PoliceRS\\yantai_sync \
      --token-file D:\\PoliceRS\\secret\\sync_token.bin

布局：
  mirror/versions/<run_id>/<manifest_sha256>/...
  mirror/ACTIVE.json            当前版本指针（普通 JSON）
  staging/                      断点续传 .part
  state/sync_state.json         游标与待发 ACK
  state/sync.log                JSON 行日志
  quarantine/                   校验失败批次

退出码：0 正常；2 环境未就绪；3 认证失败；4 可重试网络错误；5 校验失败。
仅用标准库；令牌经 DPAPI(CurrentUser) 解密，绝不写日志或命令行。
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "/api/sync/v1"
CHUNK = 1 << 20
EXIT_OK, EXIT_NOT_READY, EXIT_AUTH, EXIT_RETRY, EXIT_CORRUPT = 0, 2, 3, 4, 5


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_unprotect(data: bytes) -> str:
    if os.name != "nt":
        return data.decode("utf-8")
    blob_in = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data),
                                           ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None,
                                      0x1, ctypes.byref(blob_out)):
        raise OSError("DPAPI 解密失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(blob_out.pbData)


class Logger:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **fields) -> None:
        line = json.dumps({"event": event, "ts": now_iso(), **fields},
                          ensure_ascii=False)
        print(line, flush=True)
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


class Api:
    def __init__(self, base_url: str, token: str, logger: Logger,
                 proxy: str | None = None):
        self.base = base_url.rstrip("/")
        self.token = token
        self.log = logger
        # 默认直连：Windows 系统代理常把内网/尾网域名解析到本地代理而握手失败。
        handlers = [] if proxy == "system" else [
            urllib.request.ProxyHandler({} if not proxy else {"https": proxy, "http": proxy})]
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, path: str, method: str = "GET", body: dict | None = None,
                headers: dict | None = None, timeout: int = 60) -> tuple[int, dict, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Accept", "application/json")
        request.add_header("Accept-Encoding", "identity")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read()
                return response.status, _json_or_empty(raw), dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, _json_or_empty(raw), dict(exc.headers or {})


def _json_or_empty(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else {"value": value}
    except (ValueError, UnicodeDecodeError):
        return {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class Lock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+b")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return self

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_UN)
        finally:
            self.handle.close()


class Puller:
    def __init__(self, api: Api, root: Path, channel: str, budget_s: int,
                 logger: Logger):
        self.api = api
        self.root = root
        self.channel = channel
        self.budget_s = budget_s
        self.log = logger
        self.start = time.monotonic()
        self.state_path = root / "state" / "sync_state.json"
        self.state = self._load_state()

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("pending_acks", [])
                return data
        except (OSError, ValueError):
            pass
        return {"stream_epoch": None, "last_committed_seq": 0,
                "pending_acks": [], "active_run_id": None}

    def _save_state(self) -> None:
        _atomic_json(self.state_path, self.state)

    def _path(self, suffix: str) -> str:
        return f"{API}/channels/{urllib.parse.quote(self.channel)}/{suffix}"

    def _budget_left(self) -> float:
        return self.budget_s - (time.monotonic() - self.start)

    # -------------------------------------------------------------- 下载
    def _download(self, asset: dict) -> Path:
        sha = asset["sha256"]
        target = self.root / "mirror" / "versions" / asset["_run_id"] / \
            asset["_manifest_sha"] / asset["logical_path"]
        if target.is_file() and target.stat().st_size == int(asset["bytes"]) \
                and _sha256(target) == sha:
            return target
        staging = self.root / "staging" / f"{sha}.part"
        staging.parent.mkdir(parents=True, exist_ok=True)
        offset = staging.stat().st_size if staging.is_file() else 0
        url = self.api.base + self._path(f"objects/{sha}/download")
        request = urllib.request.Request(url)
        request.add_header("Authorization", f"Bearer {self.api.token}")
        request.add_header("Accept-Encoding", "identity")
        if offset:
            request.add_header("Range", f"bytes={offset}-")
            request.add_header("If-Range", sha)
        try:
            with self.api.opener.open(request, timeout=120) as response:
                status = response.status
                etag = (response.headers.get("ETag") or "").strip('"')
                if status == 200:
                    offset = 0
                    staging.unlink(missing_ok=True)
                elif status == 206:
                    if etag and etag != sha:
                        raise OSError("ETag 与清单摘要不一致")
                    content_range = response.headers.get("Content-Range") or ""
                    if not content_range.startswith(f"bytes {offset}-"):
                        raise OSError(f"Content-Range 起点不符：{content_range}")
                else:
                    raise OSError(f"下载状态异常：{status}")
                with staging.open("ab" if offset else "wb") as fh:
                    for chunk in iter(lambda: response.read(CHUNK), b""):
                        fh.write(chunk)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and staging.is_file() \
                    and staging.stat().st_size == int(asset["bytes"]):
                pass
            elif exc.code in (401, 403):
                raise PermissionError(f"下载被拒绝：{exc.code}") from exc
            else:
                raise OSError(f"下载失败 HTTP {exc.code}") from exc
        size = staging.stat().st_size if staging.is_file() else 0
        if size != int(asset["bytes"]) or _sha256(staging) != sha:
            staging.unlink(missing_ok=True)
            raise ValueError(f"校验失败 {asset['logical_path']}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging, target)
        return target

    def _install(self, run_id: str, manifest: dict,
                 verify_manifest: bool = True) -> dict:
        sha = manifest["manifest_sha256"]
        if verify_manifest:
            computed = hashlib.sha256(canonical(
                {k: v for k, v in manifest.items()
                 if k != "manifest_sha256"})).hexdigest()
            if computed != sha:
                raise ValueError(f"清单摘要不符：{run_id}")
        for asset in manifest.get("assets") or []:
            if asset.get("asset_class") != "core":
                continue
            enriched = dict(asset)
            enriched["_run_id"] = run_id
            enriched["_manifest_sha"] = sha
            if self._budget_left() <= 0:
                raise TimeoutError("time budget exceeded")
            self._download(enriched)
        version_dir = self.root / "mirror" / "versions" / run_id / sha
        _atomic_json(version_dir / "manifest.json", manifest)
        return {"run_id": run_id, "manifest_sha256": sha,
                "version_dir": str(version_dir)}

    def _commit(self, seq: int, epoch: str, run_id: str, manifest_sha: str,
                version_dir: str) -> None:
        _atomic_json(self.root / "mirror" / "ACTIVE.json", {
            "stream_epoch": epoch, "seq": seq, "run_id": run_id,
            "manifest_sha256": manifest_sha, "version_dir": version_dir,
            "committed_at": now_iso(),
        })
        self.state.update({"stream_epoch": epoch,
                           "last_committed_seq": seq,
                           "active_run_id": run_id})
        ack = {"seq": seq, "run_id": run_id, "manifest_sha256": manifest_sha,
               "committed_at": now_iso(), "stream_epoch": epoch}
        if not any(item.get("seq") == seq for item in self.state["pending_acks"]):
            self.state["pending_acks"].append(ack)
        self._save_state()

    # -------------------------------------------------------------- 协议
    def _fetch_manifest(self, run_id: str, sha: str) -> dict:
        status, body, _ = self.api.request(
            self._path(f"releases/{urllib.parse.quote(run_id)}/manifests/{sha}"))
        if status == 401:
            raise PermissionError("清单认证失败")
        if status != 200:
            raise OSError(f"清单读取失败 HTTP {status}")
        return body

    def _apply_baseline(self) -> None:
        status, doc, _ = self.api.request(self._path("baselines/latest"))
        if status != 200:
            raise OSError(f"基线读取失败 HTTP {status}")
        digest = hashlib.sha256(canonical(
            {k: v for k, v in doc.items()
             if k not in ("digest", "baseline_id")})).hexdigest()
        if digest != doc.get("digest"):
            raise ValueError("基线摘要不符")
        run_id, sha = doc["run_id"], doc["manifest_sha256"]
        installed = self._install(run_id, doc, verify_manifest=False)
        self._commit(int(doc["at_seq"]), doc["stream_epoch"], run_id, sha,
                     installed["version_dir"])
        status, _, _ = self.api.request(
            self._path(f"baselines/{doc['baseline_id']}/receipt"), "PUT", {
                "digest": doc["digest"], "at_seq": doc["at_seq"],
                "committed_at": now_iso()})
        if status not in (200, 201):
            self.log.log("baseline_receipt_failed", status=status)
        self.log.log("baseline_applied", run_id=run_id, seq=doc["at_seq"])

    def _flush_acks(self) -> None:
        remaining = []
        for ack in list(self.state.get("pending_acks") or []):
            status, body, _ = self.api.request(
                self._path(f"receipts/{ack['seq']}"), "PUT", ack)
            if status in (200, 201):
                self.log.log("ack", seq=ack["seq"],
                             duplicate=bool((body or {}).get("duplicate")))
            else:
                remaining.append(ack)
        self.state["pending_acks"] = remaining
        self._save_state()

    def _changes(self) -> None:
        epoch = self.state.get("stream_epoch")
        after = int(self.state.get("last_committed_seq") or 0)
        if not epoch:
            self._apply_baseline()
            epoch = self.state["stream_epoch"]
            after = int(self.state["last_committed_seq"])
        through = None
        while True:
            query = f"changes?epoch={urllib.parse.quote(epoch)}&after={after}"
            if through is not None:
                query += f"&through={through}"
            status, body, _ = self.api.request(self._path(query))
            if status == 410:
                self.log.log("cursor_expired", after=after)
                self._apply_baseline()
                return
            if status == 401:
                raise PermissionError("游标认证失败")
            if status != 200:
                raise OSError(f"流水读取失败 HTTP {status}")
            through = body.get("through_seq") or after
            for item in body.get("items") or []:
                if self._budget_left() <= 0:
                    raise TimeoutError("time budget exceeded")
                run_id, sha = item["run_id"], item["manifest_sha256"]
                manifest = self._fetch_manifest(run_id, sha)
                installed = self._install(run_id, manifest)
                self._commit(int(item["seq"]), epoch, run_id, sha,
                             installed["version_dir"])
                self.log.log("committed", seq=item["seq"], run_id=run_id,
                             action=item.get("action"))
            after = int(body.get("next_after") or after)
            if not body.get("has_more"):
                break
        self._flush_acks()

    def run(self) -> int:
        latest_status, latest, _ = self.api.request(self._path("latest"))
        if latest_status == 401:
            return EXIT_AUTH
        if latest_status != 200:
            return EXIT_RETRY
        if latest.get("stream_epoch") != self.state.get("stream_epoch"):
            self.log.log("epoch_change", server=latest.get("stream_epoch"),
                         local=self.state.get("stream_epoch"))
            self.state["stream_epoch"] = None
            self.state["last_committed_seq"] = 0
            self._save_state()
        self._changes()
        return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="烟台增量同步拉取")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--channel", default="yantai-core")
    parser.add_argument("--root", default=r"D:\PoliceRS\yantai_sync")
    parser.add_argument("--token-file", required=True,
                        help="DPAPI(CurrentUser) 加密的令牌文件；'-' 从标准输入读取明文")
    parser.add_argument("--budget", type=int, default=780,
                        help="单轮软预算秒数（默认 780，硬上限 14 分钟）")
    parser.add_argument("--proxy", default="",
                        help="HTTP(S) 代理；默认直连，'system' 使用系统代理设置")
    args = parser.parse_args(argv)
    root = Path(args.root)
    logger = Logger(root / "state" / "sync.log")
    try:
        if args.token_file == "-":
            token = sys.stdin.readline().strip()
        else:
            token = dpapi_unprotect(Path(args.token_file).read_bytes()).strip()
        if not token:
            raise OSError("令牌为空")
        root.mkdir(parents=True, exist_ok=True)
        for name in ("mirror", "staging", "state", "quarantine"):
            (root / name).mkdir(parents=True, exist_ok=True)
        if not os.access(root, os.W_OK):
            logger.log("not_ready", reason="root 不可写")
            return EXIT_NOT_READY
        with Lock(root / "state" / "sync.lock"):
            api = Api(args.base_url, token, logger, args.proxy)
            puller = Puller(api, root, args.channel, args.budget, logger)
            code = puller.run()
            logger.log("done", exit=code,
                       seq=puller.state.get("last_committed_seq"))
            return code
    except PermissionError as exc:
        logger.log("auth_failed", error=str(exc)[:200])
        return EXIT_AUTH
    except TimeoutError as exc:
        logger.log("budget_exhausted", error=str(exc))
        return EXIT_OK
    except ValueError as exc:
        logger.log("corrupt", error=str(exc)[:300])
        return EXIT_CORRUPT
    except OSError as exc:
        logger.log("retry", error=f"{type(exc).__name__}: {exc}"[:300])
        return EXIT_RETRY
    except BlockingIOError:
        logger.log("locked")
        return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())