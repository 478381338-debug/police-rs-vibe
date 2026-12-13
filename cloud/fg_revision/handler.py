"""C07 OBS 更正投递函数（FunctionGraph 入口的本地可测实现）。

约束：
- 只做反序列化、来源校验、大小/字段检查、摘要计算与规范化；
- 不访问业务数据库，不发起签收；敏感异常只记录错误类型与摘要；
- 输出键按 地区/资产/目标版本/内容摘要 决定：相同输入可安全重试，不同内容不互相覆盖；
- 事件缺对象版本且无法证明未被覆盖时隔离。
"""
from __future__ import annotations

import hashlib
import json
from typing import Callable, Mapping

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import material_impact  # noqa: E402

MAX_BYTES = 2 * 1024 * 1024
PREFIX = "incoming/"
SUFFIX = ".revision.json"
QUARANTINE_PREFIX = "quarantine/"
NORMALIZED_PREFIX = "normalized/"


def _head_key(record: Mapping) -> str:
    """键只由业务内容决定：相同输入重试得到同一键，不同内容不互相覆盖。"""
    digest = str(record.get("payload_digest") or "")
    if not digest:
        digest = hashlib.sha256(
            json.dumps(record, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
    return (f"{NORMALIZED_PREFIX}{record.get('region')}/{record.get('asset')}"
            f"/v{record.get('to_version')}/{digest[:16]}.json")


def _parse_event(event: Mapping) -> tuple[dict | None, str]:
    records = (event or {}).get("Records") or []
    if len(records) != 1:
        return None, "bad_event_shape"
    record = records[0] or {}
    if str(record.get("eventName") or "") != "ObjectCreated:Put":
        return None, "not_object_created"
    obs = record.get("obs") or {}
    bucket = str((obs.get("bucket") or {}).get("name") or "")
    obj = obs.get("object") or {}
    key = str(obj.get("key") or "")
    version = str(obj.get("versionId") or "")
    size = obj.get("size")
    if not bucket or not key:
        return None, "missing_bucket_or_key"
    if not key.startswith(PREFIX) or not key.endswith(SUFFIX):
        return None, "out_of_scope_key"
    if not version:
        return None, "missing_object_version"
    if size is not None and int(size) > MAX_BYTES:
        return None, "object_too_large"
    return {"bucket": bucket, "key": key, "version": version,
            "size": int(size) if size is not None else None}, ""


def process_event(event: Mapping, *,
                  allowed_buckets: set[str],
                  get_object: Callable[[str, str, str], bytes | None],
                  put_object: Callable[[str, str, bytes], None]) -> dict:
    """返回处理回执；不抛异常（异常写成隔离摘要）。"""
    parsed, reason = _parse_event(event)
    if parsed is None:
        return {"status": "ignored", "reason": reason,
                "change_id": None, "object_version": None,
                "normalized_key": None, "error_type": None}
    if parsed["bucket"] not in allowed_buckets:
        return {"status": "ignored", "reason": "bucket_not_allowed",
                "change_id": None, "object_version": parsed["version"],
                "normalized_key": None, "error_type": None}
    try:
        raw = get_object(parsed["bucket"], parsed["key"], parsed["version"])
    except Exception as exc:  # noqa: BLE001 - 只记录错误类型
        return {"status": "quarantined", "reason": "read_failed",
                "change_id": None, "object_version": parsed["version"],
                "normalized_key": None, "error_type": type(exc).__name__}
    if raw is None:
        return {"status": "quarantined", "reason": "object_version_unavailable",
                "change_id": None, "object_version": parsed["version"],
                "normalized_key": None, "error_type": None}
    if len(raw) > MAX_BYTES:
        return {"status": "quarantined", "reason": "object_too_large",
                "change_id": None, "object_version": parsed["version"],
                "normalized_key": None, "error_type": None}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {"status": "quarantined", "reason": "bad_json",
                "change_id": None, "object_version": parsed["version"],
                "normalized_key": None, "error_type": "JSONDecodeError"}
    revision, problems = material_impact.validate_revision(payload)
    blocking = [item for item in problems
                if item["code"] in ("missing_field", "bad_time", "timezone_missing",
                                    "bad_direction", "available_before_effective",
                                    "content_digest_mismatch")]
    if blocking:
        summary = {"source_key": parsed["key"], "object_version": parsed["version"],
                   "problems": problems}
        key = f"{QUARANTINE_PREFIX}{parsed['version']}/{revision.get('change_id') or 'unknown'}.json"
        put_object(parsed["bucket"], key, json.dumps(summary, ensure_ascii=False).encode("utf-8"))
        return {"status": "quarantined", "reason": blocking[0]["code"],
                "change_id": revision.get("change_id"),
                "object_version": parsed["version"],
                "normalized_key": key, "error_type": None}
    record = {**revision, "object_key": parsed["key"],
              "object_version": parsed["version"]}
    key = _head_key(record)
    put_object(parsed["bucket"], key,
               json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return {"status": "accepted", "reason": "",
            "change_id": revision.get("change_id"),
            "object_version": parsed["version"],
            "normalized_key": key, "error_type": None,
            "content_sha256": revision.get("payload_digest")}
