"""证据文件存储：本地目录（默认）与华为云 OBS。

本地模式保持原有 ``instance/evidence/<case>/<sha前16>_<文件名>`` 布局；
OBS 模式把同一对象键上传到私有桶，数据库里存 ``obs://bucket/key``。
下载/深校验统一走 ``materialize()``：本地直接返回路径，OBS 先拉到本地缓存再返回。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

from app import config

BACKEND = os.getenv("POLICE_STORAGE_BACKEND", "local").strip().lower()
if BACKEND not in ("local", "obs"):
    raise ValueError("POLICE_STORAGE_BACKEND 只能是 local 或 obs")

INSTANCE = Path(os.getenv("POLICE_INSTANCE_DIR", str(config.ROOT / "instance")))
EVIDENCE_DIR = Path(os.getenv("POLICE_EVIDENCE_DIR", str(INSTANCE / "evidence")))
CACHE_DIR = Path(os.getenv("POLICE_STORAGE_CACHE_DIR", str(INSTANCE / "storage_cache")))
OBS_BUCKET = os.getenv("POLICE_OBS_BUCKET", "").strip()
OBS_ENDPOINT = os.getenv("POLICE_OBS_ENDPOINT", "").strip()
OBS_AK = os.getenv("POLICE_OBS_AK", "").strip()
OBS_SK = os.getenv("POLICE_OBS_SK", "").strip()
OBS_PREFIX = os.getenv("POLICE_OBS_PREFIX", "evidence/").strip().lstrip("/")
if OBS_PREFIX and not OBS_PREFIX.endswith("/"):
    OBS_PREFIX += "/"

_OBS_CLIENT = None


def backend() -> str:
    return BACKEND


def health() -> dict:
    if BACKEND == "local":
        ok = EVIDENCE_DIR.exists() and os.access(EVIDENCE_DIR, os.W_OK)
        return {
            "backend": "local",
            "ok": ok,
            "detail": "" if ok else f"证据目录不可写：{EVIDENCE_DIR}",
        }
    try:
        _client()
        return {"backend": "obs", "ok": True, "detail": f"bucket={OBS_BUCKET}"}
    except Exception as exc:  # noqa: BLE001 - 健康检查只报告，不抛出
        return {"backend": "obs", "ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}


def _safe_name(name: str) -> str:
    import re

    cleaned = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", name or "evidence")
    return cleaned[:160] or "evidence"


def _case_dir(case_id: str) -> Path:
    return EVIDENCE_DIR / case_id


def new_temp() -> Path:
    """上传临时文件放在本地缓存目录，OBS/本地模式都适用。"""
    tmp_dir = CACHE_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir / f".upload-{uuid.uuid4().hex}.part"


def _local_target(case_id: str, filename: str, digest: str) -> Path:
    case_dir = _case_dir(case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    return case_dir / f"{digest[:16]}_{_safe_name(filename)}"


def _local_path(stored_path: str) -> Path:
    path = Path(stored_path)
    if not path.is_absolute():
        path = config.ROOT / path
    path = path.resolve()
    root = EVIDENCE_DIR.resolve()
    if path != root and root not in path.parents:
        raise PermissionError("证据路径不在受控目录内")
    return path


def _obs_key(case_id: str, filename: str, digest: str) -> str:
    return f"{OBS_PREFIX}{case_id}/{digest[:16]}_{_safe_name(filename)}"


def _client():
    global _OBS_CLIENT
    if _OBS_CLIENT is None:
        if not all((OBS_BUCKET, OBS_ENDPOINT, OBS_AK, OBS_SK)):
            raise RuntimeError(
                "POLICE_STORAGE_BACKEND=obs 时必须设置 POLICE_OBS_BUCKET/ENDPOINT/AK/SK"
            )
        from obs import ObsClient

        _OBS_CLIENT = ObsClient(
            access_key_id=OBS_AK,
            secret_access_key=OBS_SK,
            server=OBS_ENDPOINT,
        )
    return _OBS_CLIENT


def _obs_result(result, action: str) -> None:
    status = int(getattr(result, "status", 0) or 0)
    if status >= 300:
        reason = getattr(result, "reason", "")
        raise OSError(f"OBS {action} 失败：{status} {reason}")


def put_temp(case_id: str, filename: str, temp: Path, digest: str) -> str:
    """把已算好哈希的临时文件落库/上云，返回 stored_path。"""
    if BACKEND == "local":
        final = _local_target(case_id, filename, digest)
        if final.exists():
            temp.unlink(missing_ok=True)
        else:
            try:
                temp.replace(final)
            except OSError:
                shutil.copy2(temp, final)
                temp.unlink(missing_ok=True)
        try:
            return final.relative_to(config.ROOT).as_posix()
        except ValueError:
            return str(final)
    key = _obs_key(case_id, filename, digest)
    try:
        _obs_result(_client().putFile(OBS_BUCKET, key, str(temp)), "putFile")
    finally:
        temp.unlink(missing_ok=True)
    return f"obs://{OBS_BUCKET}/{key}"


def put_bytes(case_id: str, filename: str, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    temp = new_temp()
    temp.write_bytes(data)
    return put_temp(case_id, filename, temp, digest)


def put_file(case_id: str, filename: str, source: Path, digest: str | None = None) -> str:
    if digest is None:
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
    temp = new_temp()
    shutil.copy2(source, temp)
    return put_temp(case_id, filename, temp, digest)


def exists(stored_path: str) -> bool:
    if stored_path.startswith("obs://"):
        if BACKEND != "obs":
            return False
        bucket, key = _split_obs(stored_path)
        result = _client().getObjectMetadata(bucket, key)
        return int(getattr(result, "status", 0) or 0) < 300
    try:
        return _local_path(stored_path).is_file()
    except (PermissionError, OSError):
        return False


def materialize(stored_path: str) -> Path:
    """返回可直接读取的本地路径；OBS 对象会下载到缓存目录。"""
    if not stored_path.startswith("obs://"):
        path = _local_path(stored_path)
        if not path.is_file():
            raise LookupError("证据文件缺失")
        return path
    if BACKEND != "obs":
        raise RuntimeError("当前是 local 存储，但证据记录指向 OBS")
    bucket, key = _split_obs(stored_path)
    cache = CACHE_DIR / "objects" / hashlib.sha256(stored_path.encode("utf-8")).hexdigest()[:40]
    if cache.is_file():
        return cache
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_name(cache.name + f".{uuid.uuid4().hex}.part")
    try:
        _obs_result(_client().getObject(bucket, key, downloadPath=str(tmp)), "getObject")
        tmp.replace(cache)
    finally:
        tmp.unlink(missing_ok=True)
    return cache


def delete(stored_path: str) -> None:
    if stored_path.startswith("obs://"):
        if BACKEND == "obs":
            bucket, key = _split_obs(stored_path)
            _obs_result(_client().deleteObject(bucket, key), "deleteObject")
        return
    try:
        _local_path(stored_path).unlink(missing_ok=True)
    except (PermissionError, OSError):
        pass


def _split_obs(stored_path: str) -> tuple[str, str]:
    rest = stored_path[len("obs://") :]
    bucket, _, key = rest.partition("/")
    if not bucket or not key:
        raise ValueError("OBS 证据路径格式不正确")
    return bucket, key