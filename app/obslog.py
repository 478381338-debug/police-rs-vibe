"""LTS 结构化审计日志：单行 JSON，仅白名单字段，避免敏感信息落盘。

ICAgent 采集进程 stdout；本模块不读取业务正文，也不接受任意字段。
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

_FIELDS = {
    "agent_run_id", "event_id", "source_run_id", "execution_env", "gate",
    "latency_ms", "blocked_reason", "role", "endpoint", "http_status",
    "tool_count", "answer_chars", "version",
}

_logger = logging.getLogger("police.audit")
if not _logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False


def emit(event: str, **fields) -> None:
    record = {"event": event, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for key in _FIELDS:
        value = fields.get(key)
        if value is not None:
            record[key] = value
    _logger.info(json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str))