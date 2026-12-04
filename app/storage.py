"""证据文件存储：本地目录（默认）、华为云 OBS 与 S3/MinIO 对象存储。

本地模式保持原有 ``instance/evidence/<case>/<sha前16>_<文件名>`` 布局；
OBS/S3(MinIO) 模式把同一对象键上传到私有桶，数据库里存 ``obs://bucket/key`` 或 ``s3://bucket/key``。
下载/深校验统一走 ``materialize()``：本地直接返回路径，远端先拉到本地缓存再返回。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import requests

from app import config

BACKEND = os.getenv("POLICE_STORAGE_BACKEND", "local").strip().lower()
if BACKEND == "minio":
    BACKEND = "s3"
if BACKEND not in ("local", "obs", "s3"):
    raise ValueError("POLICE_STORAGE_BACKEND 只能是 local、obs 或 s3/minio")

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

S3_BUCKET = os.getenv("POLICE_S3_BUCKET", OBS_BUCKET).strip()
S3_ENDPOINT = os.getenv("POLICE_S3_ENDPOINT", OBS_ENDPOINT).strip().rstrip("/")
S3_AK = os.getenv("POLICE_S3_AK", OBS_AK).strip()
S3_SK = os.getenv("POLICE_S3_SK", OBS_SK).strip()
S3_REGION = os.getenv("POLICE_S3_REGION", "us-east-1").strip() or "us-east-1"
S3_PREFIX = os.getenv("POLICE_S3_PREFIX", OBS_PREFIX).strip().lstrip("/")
if S3_PREFIX and not S3_PREFIX.endswith("/"):
    S3_PREFIX += "/"

_OBS_CLIENT = None


def backend() -> str:
    return BACKEND


def _s3_sign_headers(method: str, bucket: str, key: str, payload_hash: str) -> tuple[str, dict[str, str]]:
    if not all((S3_BUCKET, S3_ENDPOINT, S3_AK, S3_SK)):
        raise RuntimeError("POLICE_STORAGE_BACKEND=s3 时必须设置 POLICE_S3_BUCKET/ENDPOINT/AK/SK")
    parsed = urlparse(S3_ENDPOINT)
    host = parsed.netloc
    base_path = parsed.path.rstrip("/")
    canonical_uri = f"{base_path}/{quote(bucket, safe='')}/{quote(key, safe='/')}"
    url = f"{parsed.scheme}://{host}{canonical_uri}"
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
    canonical_req = "\n".join([method, canonical_uri, "", canonical_headers, signed_headers, payload_hash])
    scope = f"{date_stamp}/{S3_REGION}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_req.encode("utf-8")).hexdigest(),
    ])

    def _sign(k: bytes, msg: str) -> bytes:
        return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + S3_SK).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, S3_REGION)
    k_service = _sign(k_region, "s3")
    k_signing = _sign(k_service, "aws4_request")
    sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth = f"AWS4-HMAC-SHA256 Credential={S3_AK}/{scope}, SignedHeaders={signed_headers}, Signature={sig}"
    return url, {
        "Authorization": auth,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }


def _s3_request(method: str, bucket: str, key: str, data: bytes = b"") -> requests.Response:
    payload_hash = hashlib.sha256(data).hexdigest() if method == "PUT" else hashlib.sha256(b"").hexdigest()
    url, headers = _s3_sign_headers(method, bucket, key, payload_hash)
    resp = requests.request(method, url, headers=headers, data=data if method == "PUT" else None, timeout=30)
    if resp.status_code >= 300 and method != "HEAD":
        raise OSError(f"S3/MinIO {method} 失败：{resp.status_code} {resp.text[:160]}")
    return resp


def _s3_ensure_bucket() -> None:
    if not S3_BUCKET:
        return
    url, headers = _s3_sign_headers("HEAD", S3_BUCKET, "", hashlib.sha256(b"").hexdigest())
    resp = requests.request("HEAD", url, headers=headers, timeout=5)
    if resp.status_code == 404:
        put_url, put_headers = _s3_sign_headers("PUT", S3_BUCKET, "", hashlib.sha256(b"").hexdigest())
        put_resp = requests.request("PUT", put_url, headers=put_headers, timeout=10)
        if put_resp.status_code >= 300 and put_resp.status_code != 409:
            raise OSError(f"创建 S3 桶 {S3_BUCKET} 失败：{put_resp.status_code} {put_resp.text[:160]}")


def health() -> dict:
    if BACKEND == "local":
        ok = EVIDENCE_DIR.exists() and os.access(EVIDENCE_DIR, os.W_OK)
        return {
            "backend": "local",
            "ok": ok,
            "detail": "" if ok else f"证据目录不可写：{EVIDENCE_DIR}",
        }
    if BACKEND == "s3":
        try:
            _s3_ensure_bucket()
            url, headers = _s3_sign_headers("HEAD", S3_BUCKET, "", hashlib.sha256(b"").hexdigest())
            resp = requests.request("HEAD", url, headers=headers, timeout=5)
            ok = resp.status_code < 400
            return {"backend": "s3", "ok": ok, "detail": f"bucket={S3_BUCKET}" if ok else f"HTTP {resp.status_code}"}
        except Exception as exc:  # noqa: BLE001
            return {"backend": "s3", "ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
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
    if BACKEND == "s3":
        key = f"{S3_PREFIX}{case_id}/{digest[:16]}_{_safe_name(filename)}"
        try:
            _s3_ensure_bucket()
            _s3_request("PUT", S3_BUCKET, key, temp.read_bytes())
        finally:
            temp.unlink(missing_ok=True)
        return f"s3://{S3_BUCKET}/{key}"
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
    if stored_path.startswith("s3://"):
        if BACKEND != "s3":
            return False
        bucket, key = _split_uri(stored_path, "s3://")
        resp = _s3_request("HEAD", bucket, key)
        return resp.status_code < 300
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
    """返回可直接读取的本地路径；OBS/S3 对象会下载到缓存目录。"""
    if stored_path.startswith("s3://"):
        if BACKEND != "s3":
            raise RuntimeError("当前不是 s3 存储，但证据记录指向 S3/MinIO")
        bucket, key = _split_uri(stored_path, "s3://")
        cache = CACHE_DIR / "objects" / hashlib.sha256(stored_path.encode("utf-8")).hexdigest()[:40]
        if cache.is_file():
            return cache
        cache.parent.mkdir(parents=True, exist_ok=True)
        resp = _s3_request("GET", bucket, key)
        tmp = cache.with_name(cache.name + f".{uuid.uuid4().hex}.part")
        try:
            tmp.write_bytes(resp.content)
            tmp.replace(cache)
        finally:
            tmp.unlink(missing_ok=True)
        return cache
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
    if stored_path.startswith("s3://"):
        if BACKEND == "s3":
            bucket, key = _split_uri(stored_path, "s3://")
            _s3_request("DELETE", bucket, key)
        return
    if stored_path.startswith("obs://"):
        if BACKEND == "obs":
            bucket, key = _split_obs(stored_path)
            _obs_result(_client().deleteObject(bucket, key), "deleteObject")
        return
    try:
        _local_path(stored_path).unlink(missing_ok=True)
    except (PermissionError, OSError):
        pass


def _split_uri(stored_path: str, prefix: str) -> tuple[str, str]:
    rest = stored_path[len(prefix) :]
    bucket, _, key = rest.partition("/")
    if not bucket or not key:
        raise ValueError("对象存储路径格式不正确")
    return bucket, key


def _split_obs(stored_path: str) -> tuple[str, str]:
    return _split_uri(stored_path, "obs://")