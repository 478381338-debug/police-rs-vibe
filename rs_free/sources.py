"""T02/T03 免费来源适配器：搜景、检查费用、区间探测、缓存恢复与校验。"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from .policy import FreeOnlyPolicy, PolicyDecision
from .util import (append_jsonl, now_iso, rel, safe_under, sha256_file,
                   write_json)

EARTH_SEARCH = "https://earth-search.aws.element84.com/v1"
MPC_STAC = "https://planetarycomputer.microsoft.com/api/stac/v1"
BANDS = ("blue", "green", "red", "nir", "swir16", "swir22", "scl")


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text)


class SourceAdapter:
    def __init__(self, policy: FreeOnlyPolicy, ledger_path: str | Path,
                 root: str | Path, tmp_dir: str | Path, run_id: str,
                 sleep_fn=time.sleep, clock_fn=time.time):
        self.policy = policy
        self.policy.ledger_path = Path(ledger_path)
        self.root = Path(root)
        self.tmp_dir = Path(tmp_dir)
        self.run_id = run_id
        self.sleep = sleep_fn
        self.clock = clock_fn
        self.attempts: dict[tuple[str, str], int] = {}
        self._search_cache: dict[tuple, list[dict]] = {}

    # ------------------------------------------------------------ sessions
    def _open(self, url: str, provider: str, operation: str,
              *, method: str | None = None, data: bytes | None = None,
              headers: dict[str, str] | None = None, timeout: float = 30.0,
              bytes_estimate: int = 0, **kwargs: Any):
        # 同主机串行限速 1 req/s
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        last = self.policy.host_last_request.get(host, 0.0)
        wait = 1.0 - (self.clock() - last)
        if wait > 0:
            self.sleep(min(wait, 1.0))
        decision = self.policy.authorize_url(
            url, provider, operation, bytes_estimate=bytes_estimate, **kwargs)
        if not decision.allowed:
            raise PermissionError(f"policy blocked {provider}/{operation}: "
                                  f"{decision.reason}")
        req_headers = {"User-Agent": "yantai-rs-free/1.0"}
        if headers:
            req_headers.update(headers)
        req = __import__("urllib.request", fromlist=["Request"]).Request(
            url, data=data, headers=req_headers, method=method)
        opacity = {}
        for k, v in kwargs.items():
            if k.startswith("_"):
                opacity[k[1:]] = v
        if opacity:
            # 约定：kwargs 里以下划线开头的是本地元数据，不参与策略判定
            pass
        resp = self.policy.open_url(
            url, provider, operation, headers=req_headers, timeout=timeout,
            data=data, method=method,
            **{k: v for k, v in kwargs.items() if not k.startswith("_")})
        self.policy.host_last_request[host] = self.clock()
        return resp

    def _get_json(self, url: str, provider: str, operation: str,
                  body: dict | None = None, max_pages: int = 20) -> tuple[list[Any], list[dict]]:
        pages = []
        docs = []
        current = url
        current_body = body
        for idx in range(max_pages):
            data = json.dumps(current_body).encode() if current_body is not None else None
            headers = {"Accept": "application/json"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            m = "POST" if current_body is not None else "GET"
            last_exc = None
            raw = None
            status = None
            for _attempt in range(3):
                try:
                    with self._open(current, provider, operation, method=m, data=data,
                                    headers=headers, timeout=45) as resp:
                        raw = resp.read()
                        status = getattr(resp, "status", 200)
                    last_exc = None
                    break
                except urllib.error.HTTPError as exc:
                    body_bytes = 0
                    try:
                        err_body = exc.read(4096) or b""
                        body_bytes = len(err_body)
                    except Exception:  # noqa: BLE001
                        pass
                    self.policy.record_transfer(provider, operation, current, body_bytes,
                                                f"http_{exc.code}", str(exc)[:200])
                    if exc.code in (429, 500, 502, 503, 504):
                        ra = None
                        try:
                            ra_raw = exc.headers.get("Retry-After") if exc.headers else None
                            if ra_raw and str(ra_raw).strip().isdigit():
                                ra = min(max(float(ra_raw), 0.1), 15.0)
                        except Exception:  # noqa: BLE001
                            ra = None
                        last_exc = RuntimeError(f"HTTP {exc.code}: {exc.reason}")
                        self.sleep(ra if ra is not None else 2.0 * (_attempt + 1))
                        continue
                    raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from exc
                except PermissionError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.policy.record_transfer(provider, operation, current, 0,
                                                f"err_{type(exc).__name__}", str(exc)[:200])
                    last_exc = exc
                    self.sleep(2.0 * (_attempt + 1))
            if last_exc is not None:
                raise RuntimeError(f"request_failed:{type(last_exc).__name__}: {last_exc}") from last_exc
            self.policy.record_transfer(provider, operation, current, len(raw),
                                        f"http_{status}")
            try:
                doc = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise RuntimeError("non_json_response_isolated") from exc
            docs.append(doc)
            pages.append({"url": current, "status": status, "bytes": len(raw)})
            if not isinstance(doc, dict) or not (
                    doc.get("features") or doc.get("collections") or doc.get("value")):
                break
            nxt = next((l for l in (doc.get("links") or [])
                        if l.get("rel") == "next"), None)
            if not nxt:
                break
            link = nxt.get("href") or ""
            if nxt.get("method", "GET").upper() == "POST":
                target = urllib.parse.urljoin(current, link) if link else current
                new_body = dict(nxt.get("body") or {})
                if not new_body or new_body == current_body:
                    break
                current_body = new_body
                current = target
            else:
                current = urllib.parse.urljoin(current, link)
                current_body = None
        return docs, pages

    def discover_collections(self) -> dict:
        docs, pages = self._get_json(f"{EARTH_SEARCH}/collections", "earth_search",
                                    "discover_collections")
        ids = [c.get("id") for d in docs for c in (d or {}).get("collections", [])]
        return {"collections": ids, "pages": pages,
                "has_sentinel2_l2a": "sentinel-2-l2a" in ids,
                "checked_at": now_iso()}

    # ----------------------------------------------------------- STAC search
    def search_earth_search(self, bbox: list[float], datetime_range: str,
                            collection: str = "sentinel-2-l2a",
                            max_items: int = 200) -> dict:
        from mining_watch import fetch
        body = {
            "collections": [collection],
            "bbox": [float(v) for v in bbox],
            "datetime": fetch.rfc3339_range(datetime_range),
            "limit": 100,
        }
        cache_key = (tuple(float(v) for v in bbox), datetime_range, collection)
        if cache_key in self._search_cache:
            docs, pages = self._search_cache[cache_key], [{"cached": True}]
        else:
            docs, pages = self._get_json(
                f"{EARTH_SEARCH}/search", "earth_search", "search_scenes",
                body=body, max_pages=self.policy.rules["max_pages_per_search"])
            self._search_cache[cache_key] = docs
        items = [fetch.attach_scale_metadata(it)
                 for d in docs for it in (d or {}).get("features", [])]
        partial = len(items) >= max_items
        return {"provider": "earth_search", "collection": collection,
                "bbox": bbox, "datetime": datetime_range,
                "items": items[:max_items], "pages": pages,
                "partial_search": partial, "checked_at": now_iso()}

    def search_mpc(self, bbox: list[float], datetime_range: str | None = None,
                   collection: str = "sentinel-2-l2a",
                   max_items: int = 100) -> dict:
        from mining_watch import fetch
        body: dict[str, Any] = {
            "collections": [collection],
            "bbox": [float(v) for v in bbox],
            "limit": min(int(max_items), 100),
        }
        if datetime_range:
            body["datetime"] = fetch.rfc3339_range(datetime_range)
        docs, pages = self._get_json(
            f"{MPC_STAC}/search", "mpc", "search_scenes", body=body,
            max_pages=self.policy.rules["max_pages_per_search"])
        items = [it for d in docs for it in (d or {}).get("features", [])]
        return {"provider": "mpc", "collection": collection, "items": items[:max_items],
                "pages": pages, "checked_at": now_iso()}

    def sign_mpc_url(self, href: str) -> str:
        """仅在内存中申请短时匿名免费 SAS 签名，不写入配置或资产表。"""
        d = self.policy.authorize_url(
            href, "mpc", "mpc_sign_prep", bytes_estimate=512)
        if not d.allowed:
            raise PermissionError(f"policy blocked mpc sign: {d.reason}")
        d_token = self.policy.authorize_url(
            f"{MPC_STAC}/sas/token", "mpc", "sas_token_anonymous",
            bytes_estimate=512)
        if not d_token.allowed:
            raise PermissionError(f"policy blocked mpc token: {d_token.reason}")
        import planetary_computer
        signed = str(planetary_computer.sign_url(href))
        self.policy.record_transfer("mpc", "sas_sign_anonymous", href.split("?")[0],
                                    256, "ok", "ephemeral_sas_not_persisted")
        return signed

    def read_cog_window(self, href: str, provider: str, target_crs: str,
                        target_transform, width: int, height: int,
                        *, resampling: str = "bilinear",
                        sign_mpc: bool = False,
                        dtype: str = "float32",
                        nodata_val: float | None = None) -> tuple[Any, dict]:
        """经策略校验、Range 探测与重投影后读取 COG 指定窗口（SAS 仅在内存使用）。"""
        import numpy as np
        import rasterio
        from rasterio.enums import Resampling
        from rasterio.vrt import WarpedVRT
        from mining_watch import fetch

        fetch.configure_transport(verbose=False)
        resamp_map = {
            "nearest": Resampling.nearest,
            "bilinear": Resampling.bilinear,
            "average": Resampling.average,
        }
        rs = resamp_map.get(resampling, Resampling.bilinear)
        last_exc = None
        for attempt in range(2):
            actual_url = self.sign_mpc_url(href) if (sign_mpc or provider == "mpc") else href
            est_bytes = int(width) * int(height) * 4
            d = self.policy.reserve_bytes(provider, "cog_read", actual_url, est_bytes)
            if not d.allowed:
                raise PermissionError(f"policy blocked {provider}: {d.reason}")
            pr = self.range_probe(actual_url, provider=provider, nbytes=512)
            if not pr.get("ok"):
                self.policy.release_reserved(est_bytes)
                if attempt == 0 and pr.get("status") in (401, 403) and provider == "mpc":
                    continue
                raise RuntimeError(f"range_probe_failed:{pr.get('reason') or pr.get('status')}")
            try:
                with rasterio.open(actual_url) as src:
                    src_nd = src.nodata if nodata_val is None else nodata_val
                    vrt_opts: dict[str, Any] = {
                        "crs": target_crs,
                        "transform": target_transform,
                        "width": int(width),
                        "height": int(height),
                        "resampling": rs,
                    }
                    if src_nd is not None:
                        vrt_opts["nodata"] = src_nd
                    with WarpedVRT(src, **vrt_opts) as vrt:
                        arr = vrt.read(1).astype(dtype)
                        if src_nd is not None and np.issubdtype(arr.dtype, np.floating):
                            arr = np.where(arr == src_nd, np.nan, arr)
                        info = {
                            "provider": provider,
                            "url_hash": decision_hash(href.split("?")[0]),
                            "crs": str(src.crs),
                            "src_nodata": src.nodata,
                            "bytes_estimate": int(arr.nbytes),
                        }
                self.policy.record_transfer(
                    provider, "cog_window_read", href.split("?")[0],
                    int(arr.nbytes), "ok", f"window={width}x{height}",
                    reserved_estimate=est_bytes)
                return arr, info
            except Exception as exc:  # noqa: BLE001
                self.policy.record_transfer(
                    provider, "cog_window_read", href.split("?")[0],
                    0, f"err_{type(exc).__name__}", str(exc)[:180],
                    reserved_estimate=est_bytes)
                last_exc = exc
                if attempt == 0 and provider == "mpc":
                    continue
                raise
        raise RuntimeError(f"cog_window_read_failed: {last_exc}")

    def search_cdse_odata(self, bbox: list[float], datetime_range: str,
                          product_type: str = "S2MSI2A") -> dict:
        """CDSE OData 仅做目录查询；缺免费登录时不下载。"""
        if not self.policy.free_login_available:
            d = self.policy.check(
                "cdse_odata", "search_catalog",
                f"https://catalog.dataspace.copernicus.eu/odata/v1/Products",
                auth_mode="verified_free_login")
            return {"provider": "cdse_odata", "items": [],
                    "blocked_reason": d.reason, "checked_at": now_iso()}
        w, s, e, n = bbox
        poly = (f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))")
        start = datetime_range.split("/")[0]
        end = datetime_range.split("/")[-1]
        filt = (f"Collection/Name eq 'SENTINEL-2' and "
                f"OData.CSC.Intersects(area=geography'SRID=4326;{poly}') and "
                f"ContentDate/Start ge {start}T00:00:00.000Z and "
                f"ContentDate/Start le {end}T23:59:59.999Z and "
                f"Attributes/OData.CSC.StringAttribute/any(att:att/Name eq "
                f"'productType' and att/Value eq '{product_type}')")
        url = ("https://catalog.dataspace.copernicus.eu/odata/v1/Products?"
               + urllib.parse.urlencode({"$filter": filt, "$top": 100}))
        docs, pages = self._get_json(url, "cdse_odata", "search_catalog")
        return {"provider": "cdse_odata",
                "items": [it for d in docs for it in (d or {}).get("value", [])],
                "pages": pages, "checked_at": now_iso()}

    # ---------------------------------------------------------- range probe
    def range_probe(self, url: str, provider: str = "earth_search",
                    nbytes: int = 1024) -> dict:
        decision = self.policy.authorize_url(
            url, provider, "range_probe", bytes_estimate=nbytes)
        if not decision.allowed:
            return {"ok": False, "blocked": True, "reason": decision.reason,
                    "url_hash": decision.url_hash}
        try:
            with self._open(url, provider, "range_probe", method="GET",
                            headers={"Range": f"bytes=0-{nbytes - 1}"},
                            timeout=30) as resp:
                status = getattr(resp, "status", 200)
                headers = {k.lower(): v for k, v in resp.headers.items()}
                data = resp.read(nbytes + 16)
        except Exception as exc:  # noqa: BLE001
            self.policy.record_transfer(provider, "range_probe", url, 0,
                                        "error", str(exc)[:200])
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                    "url_hash": decision.url_hash}
        self.policy.record_transfer(provider, "range_probe", url, len(data),
                                    f"http_{status}")
        if status == 200:
            return {"ok": False, "status": 200, "bytes_read": len(data),
                    "reason": "range_ignored_200", "url_hash": decision.url_hash}
        content_range = headers.get("content-range", "")
        ctype = headers.get("content-type", "")
        m = re.match(r"bytes\s+\d+-\d+/(\d+)", content_range)
        total = int(m.group(1)) if m else None
        is_tiff = data[:4] in (b"II*\x00", b"MM\x00*") or "tiff" in ctype.lower()
        ok = status == 206 and bool(m) and is_tiff
        return {"ok": ok, "status": status, "content_range": content_range,
                "total_bytes": total, "content_type": ctype,
                "is_tiff": is_tiff, "bytes_read": len(data),
                "reason": "" if ok else ("non_tiff_payload" if status == 206 else "not_range_tiff"),
                "url_hash": decision.url_hash}

    # -------------------------------------------------------- resumable file
    def download_file(self, url: str, dest: str | Path, provider: str,
                      max_bytes: int = 50_000_000, max_attempts: int = 3,
                      expected_sha256: str | None = None) -> dict:
        """可续传下载普通文件：写 .part，记录 ETag/长度，原子转入。"""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        meta_path = dest.with_name(dest.name + ".part.json")
        for attempt in range(1, max_attempts + 1):
            etag = None
            offset = 0
            prev_meta = {}
            if part.is_file():
                offset = part.stat().st_size
                if meta_path.is_file():
                    try:
                        prev_meta = json.loads(meta_path.read_text("utf-8"))
                    except Exception:  # noqa: BLE001
                        prev_meta = {}
                etag = prev_meta.get("etag")
            headers = {}
            if offset > 0:
                headers["Range"] = f"bytes={offset}-"
                if etag:
                    headers["If-Range"] = etag
            try:
                with self._open(url, provider, "download_asset", method="GET",
                                headers=headers, timeout=60,
                                bytes_estimate=max_bytes) as resp:
                    status = getattr(resp, "status", 200)
                    new_etag = resp.headers.get("ETag")
                    if offset > 0 and status == 200:
                        # 服务端不支持续传：重头开始
                        offset = 0
                        part.write_bytes(b"")
                    if etag and new_etag and etag != new_etag and status == 206:
                        part.write_bytes(b"")
                        part.unlink(missing_ok=True)
                        raise RuntimeError("etag_changed_restart")
                    mode = "ab" if status == 206 else "wb"
                    written = 0
                    with part.open(mode) as fh:
                        while True:
                            chunk = resp.read(1 << 20)
                            if not chunk:
                                break
                            written += len(chunk)
                            if part.stat().st_size + written > max_bytes:
                                raise RuntimeError("max_bytes_exceeded")
                            fh.write(chunk)
                    meta_path.write_text(json.dumps(
                        {"etag": new_etag, "length": part.stat().st_size,
                         "url_sha": decision_hash(url)}, ensure_ascii=False),
                        encoding="utf-8")
                    self.policy.record_transfer(provider, "download_asset", url,
                                                written, f"http_{status}")
                if expected_sha256:
                    actual = sha256_file(part)
                    if actual != expected_sha256:
                        part.unlink(missing_ok=True)
                        meta_path.unlink(missing_ok=True)
                        raise RuntimeError(
                            f"sha256_mismatch actual={actual} expected={expected_sha256}")
                os.replace(part, dest)
                meta_path.unlink(missing_ok=True)
                return {"ok": True, "path": str(dest), "bytes": dest.stat().st_size,
                        "sha256": sha256_file(dest), "attempts": attempt}
            except PermissionError as exc:
                return {"ok": False, "blocked": True, "reason": str(exc),
                        "attempts": attempt}
            except RuntimeError as exc:
                msg = str(exc)
                if msg.startswith("sha256_mismatch"):
                    return {"ok": False, "reason": msg, "attempts": attempt}
                if attempt >= max_attempts:
                    return {"ok": False, "reason": msg, "attempts": attempt}
            except Exception as exc:  # noqa: BLE001
                if attempt >= max_attempts:
                    return {"ok": False, "reason": f"{type(exc).__name__}: {exc}",
                            "attempts": attempt}
            self.sleep(min(2.0 ** (attempt - 1), 8.0))
        return {"ok": False, "reason": "attempts_exhausted", "attempts": max_attempts}

    # ------------------------------------------------------- mining restore
    def _find_item(self, scene: dict, bbox: list[float],
                   manifest_dir: Path) -> tuple[dict | None, dict]:
        scene_id = scene["scene_id"]
        date = str(scene.get("date") or str(scene.get("datetime") or "")[:10])
        detail = {"scene_id": scene_id, "searches": []}
        # 1) 本地同场景 STAC 缓存
        cache_path = manifest_dir / f"item_{_safe_name(scene_id)}.json"
        if cache_path.is_file():
            try:
                item = json.loads(cache_path.read_text(encoding="utf-8"))
                detail["searches"].append({"source": "local_item_cache", "hit": True})
                return item, detail
            except Exception:  # noqa: BLE001
                pass
        # 2) Earth Search 旧集合
        try:
            res = self.search_earth_search(bbox, f"{date}T00:00:00Z/{date}T23:59:59Z")
            detail["searches"].append({
                "source": "earth_search:sentinel-2-l2a",
                "items": len(res["items"]), "pages": len(res["pages"]),
                "partial_search": res["partial_search"]})
            for item in res["items"]:
                if item.get("id") == scene_id:
                    # 核验瓦片与集合一致
                    write_json(cache_path, item)
                    detail["matched_item"] = scene_id
                    return item, detail
        except Exception as exc:  # noqa: BLE001
            detail["searches"].append({"source": "earth_search:sentinel-2-l2a",
                                       "error": f"{type(exc).__name__}: {exc}"})
        # 3) MPC STAC 备源（目录匹配；签名/下载需另行放行）
        try:
            res = self.search_mpc(bbox, f"{date}T00:00:00Z/{date}T23:59:59Z")
            detail["searches"].append({"source": "mpc", "items": len(res["items"])})
            for item in res["items"]:
                if item.get("id") == scene_id:
                    detail["mpc_shadow_item"] = True
                    return item, detail
        except Exception as exc:  # noqa: BLE001
            detail["searches"].append({"source": "mpc",
                                       "error": f"{type(exc).__name__}: {exc}"})
        # 4) CDSE OData 目录（缺免费登录时记录拒绝依据）
        try:
            res = self.search_cdse_odata(bbox, f"{date}T00:00:00Z/{date}T23:59:59Z")
            detail["searches"].append({
                "source": "cdse_odata", "items": len(res.get("items", [])),
                "blocked_reason": res.get("blocked_reason")})
        except Exception as exc:  # noqa: BLE001
            detail["searches"].append({"source": "cdse_odata",
                                       "error": f"{type(exc).__name__}: {exc}"})
        return None, detail

    def restore_mining_scene(self, scene: dict, bbox: list[float],
                             restored_dir: Path, manifest_dir: Path,
                             *, allow_download: bool = True) -> dict:
        """恢复单个矿带场景；幂等、校验、原件与替代品分离。"""
        from mining_watch import fetch
        from scripts import yantai_fetch_open_s2 as yf

        scene_id = scene["scene_id"]
        restored_dir = Path(restored_dir)
        year = int(scene.get("year") or str(scene.get("date"))[:4])
        dest = restored_dir / "chips" / str(year) / f"{scene_id}.tif"
        record: dict[str, Any] = {
            "scene_id": scene_id, "date": scene.get("date"),
            "expected_sha256": scene.get("sha256"),
            "started_at": now_iso(), "attempts": [], "status": "pending",
        }
        # 幂等：已恢复且哈希一致则直接复用
        if dest.is_file():
            actual = sha256_file(dest)
            if not scene.get("sha256") or actual == scene["sha256"]:
                record.update({"status": "exact" if actual == scene.get("sha256")
                               else "rebuilt", "relation": "exact_replay",
                               "chip": rel(dest, self.root), "sha256": actual,
                               "reused": True, "ended_at": now_iso()})
                return record
            record["attempts"].append({"event": "existing_mismatch",
                                       "sha256": actual})
        if not allow_download:
            record.update({"status": "blocked", "reason": "download_disabled",
                           "ended_at": now_iso()})
            return record
        # 每资产加锁
        lock = dest.with_name(dest.name + ".lock")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
        except FileExistsError:
            record.update({"status": "blocked", "reason": "asset_locked",
                           "ended_at": now_iso()})
            return record
        try:
            item, search_detail = self._find_item(scene, bbox, manifest_dir)
            record["search"] = search_detail
            if item is None:
                record.update({"status": "unresolved", "reason": "no_free_source",
                               "ended_at": now_iso()})
                return record
            # 检查资产生成链接：不按文件名猜波段
            hrefs: dict[str, str] = {}
            for band in BANDS:
                href = fetch.asset_href(item, band)
                if not href:
                    record.update({"status": "unresolved",
                                   "reason": f"missing_band:{band}",
                                   "ended_at": now_iso()})
                    return record
                hrefs[band] = href
            # 每个波段先做 policy 放行 + 小字节范围探测
            probes = {}
            for band, href in hrefs.items():
                d = self.policy.authorize_url(
                    href, "earth_search", "cog_read",
                    bytes_estimate=1024)
                if not d.allowed:
                    record.update({"status": "blocked", "reason": d.reason,
                                   "ended_at": now_iso()})
                    return record
                p = self.range_probe(href, "earth_search", 1024)
                probes[band] = p
                if not p.get("ok"):
                    # 若是 MPC 主机则按 mpc 放行后方可下载
                    record["attempts"].append({"band": band, "probe": p})
                    record.update({"status": "unresolved",
                                   "reason": f"range_probe_failed:{band}",
                                   "ended_at": now_iso()})
                    return record
            record["probes"] = probes
            transform, H, W = fetch._grid_for(bbox, "EPSG:32651", 20)
            grid = ("EPSG:32651", transform, H, W)
            fetch.configure_transport(verbose=False)
            # 写入本次运行临时目录，校验后再原子迁入已验收目录
            tmp_chip = self.tmp_dir / "downloads" / f"{scene_id}.tif.partial"
            tmp_chip.parent.mkdir(parents=True, exist_ok=True)
            scl = yf.read_scl_only(item, bbox, grid)
            ratio, water = yf.valid_ratio_of(scl)
            stack = fetch.read_stack([item], bbox, resolution=20, grid=grid,
                                     bands=BANDS, workers=2)
            yf.write_chip(tmp_chip, stack, scl)
            # 校验：重开、波段、网格、哈希
            import rasterio
            with rasterio.open(tmp_chip) as src:
                ok = (src.count == len(BANDS) and src.width == W
                      and src.height == H and str(src.crs) == "EPSG:32651")
            if not ok:
                tmp_chip.unlink(missing_ok=True)
                record.update({"status": "failed", "reason": "chip_validation_failed",
                               "ended_at": now_iso()})
                return record
            actual = sha256_file(tmp_chip)
            expected = scene.get("sha256")
            if expected and actual == expected:
                relation, status = "exact_replay", "exact"
            elif expected:
                relation, status = "rebuilt_same_scene", "rebuilt"
            else:
                relation, status = "substitute", "substitute"
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp_chip, dest)
            # 更新运行内恢复清单条目
            entry = yf.build_entry(item, dest, year, self.root, ratio, water)
            entry.update({
                "source_scene_id": scene_id,
                "restored_status": status,
                "relation": relation,
                "original_chip": scene.get("chip"),
                "original_sha256": expected,
                "restored_sha256": actual,
                "source_manifest": str(scene.get("_manifest_path") or
                                       manifest_dir / "manifest_2022_2026.json"),
                "fetched_at": now_iso(),
            })
            restored_manifest = restored_dir / f"manifest_{year}.json"
            self._merge_manifest(restored_manifest, entry, bbox, scene)
            # 记录实际传输字节（芯片大小 + 探测读取）
            probe_bytes = sum(int(p.get("bytes_read") or 0) for p in probes.values())
            self.policy.record_transfer(
                "earth_search", "restore_scene_chip", hrefs["scl"],
                probe_bytes + dest.stat().st_size, "ok",
                "GDAL range stream; bytes=probe+output_chip")
            record.update({
                "status": status, "relation": relation,
                "chip": rel(dest, self.root), "sha256": actual,
                "valid_ratio": round(ratio, 4), "water_ratio": round(water, 4),
                "grid": {"width": W, "height": H, "crs": "EPSG:32651"},
                "bytes": dest.stat().st_size,
                "ended_at": now_iso(),
            })
            return record
        except Exception as exc:  # noqa: BLE001
            record.update({"status": "failed",
                           "reason": f"{type(exc).__name__}: {exc}",
                           "ended_at": now_iso()})
            return record
        finally:
            lock.unlink(missing_ok=True)

    @staticmethod
    def _merge_manifest(path: Path, entry: dict, bbox: list[float],
                        scene: dict) -> None:
        if path.is_file():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                doc = {}
        else:
            doc = {}
        if not doc:
            doc = {"aoi": "mining_belt_restored", "bbox": list(bbox),
                   "crs": "EPSG:32651", "resolution": 20,
                   "band_order": list(BANDS), "scenes": []}
        scenes = {s["scene_id"]: s for s in doc.get("scenes") or []}
        scenes[entry["scene_id"]] = entry
        doc["scenes"] = sorted(scenes.values(),
                               key=lambda s: (s.get("date") or "", s["scene_id"]))
        doc["updated_at"] = now_iso()
        write_json(path, doc)

    def restore_batch(self, scenes: list[dict], bbox: list[float],
                      restored_dir: Path, manifest_dir: Path,
                      state_path: Path, *, skip_existing: bool = True) -> dict:
        results = {"attempted": 0, "exact": 0, "rebuilt": 0, "substitute": 0,
                   "unresolved": 0, "failed": 0, "blocked": 0, "reused": 0}
        for scene in scenes:
            scene_id = scene["scene_id"]
            dest = (Path(restored_dir) / "chips" /
                    str(scene.get("year") or str(scene.get("date"))[:4]) /
                    f"{scene_id}.tif")
            if skip_existing and dest.is_file():
                actual = sha256_file(dest)
                if actual == scene.get("sha256"):
                    results["exact"] += 1
                    results["reused"] += 1
                    append_jsonl(state_path, {
                        "scene_id": scene_id, "date": scene.get("date"),
                        "status": "exact", "reused": True,
                        "chip": rel(dest, self.root), "sha256": actual,
                        "timestamp": now_iso()})
                    continue
            res = self.restore_mining_scene(scene, bbox, restored_dir,
                                            manifest_dir)
            results["attempted"] += 1
            key = res.get("status")
            if key in results:
                results[key] += 1
            if res.get("reused"):
                results["reused"] += 1
            res["timestamp"] = now_iso()
            append_jsonl(state_path, res)
            print(f"[restore] {scene_id} {res.get('status')} "
                  f"{res.get('reason', '')}", flush=True)
        return results

    # ---------------------------------------------------- local hash search
    def search_local_by_hash(self, target_hashes: dict[str, str],
                             scan_roots: list[Path]) -> dict:
        """按文件名候选与哈希核对本地是否存在同哈希副本。"""
        wanted_names = set(target_hashes)
        matches: dict[str, str] = {}
        scanned = 0
        hash_set = set(target_hashes.values())
        for base in scan_roots:
            if not base.exists():
                continue
            for path in base.rglob("*.tif"):
                name = path.name
                stem_hit = any(sid in name for sid in wanted_names)
                if not stem_hit:
                    continue
                scanned += 1
                try:
                    h = sha256_file(path)
                except OSError:
                    continue
                if h in hash_set:
                    for sid, th in target_hashes.items():
                        if th == h:
                            matches[sid] = rel(path, self.root)
        return {"target_hashes": len(target_hashes), "candidate_files_hashed": scanned,
                "matches": matches, "matched_count": len(matches),
                "scanned_roots": [str(p) for p in scan_roots],
                "checked_at": now_iso()}


def decision_hash(url: str) -> str:
    from .util import sha256_text
    return sha256_text(url)[:16]
