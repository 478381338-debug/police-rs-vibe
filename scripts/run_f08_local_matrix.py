"""F08 本地事件投递矩阵：正常/重复/缺版本/非法来源/坏 JSON/读取失败/重放。

只调用 `cloud/fg_revision/handler.process_event` 的本地实现，不连接 OBS 或
FunctionGraph。输出 local.jsonl（含既有 event_delivery.jsonl 行）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cloud.fg_revision import handler  # noqa: E402

BUCKET = "demo-material-incoming"
KEY = "incoming/demo/X/cx2.revision.json"


class Store:
    def __init__(self):
        self.objects: dict[tuple[str, str, str], bytes] = {}
        self.puts: list[str] = []

    def put(self, key: str, body: bytes, version: str = "v1") -> None:
        self.objects[(BUCKET, key, version)] = body

    def get(self, bucket: str, key: str, version: str):
        return self.objects.get((bucket, key, version))

    def put_object(self, bucket: str, key: str, body: bytes) -> None:
        self.puts.append(key)
        self.objects[(bucket, key, "out")] = body


def _event(key: str = KEY, version: str = "v1", *, size: int = 200,
           bucket: str = BUCKET, name: str = "ObjectCreated:Put") -> dict:
    return {"Records": [{"eventName": name,
                         "obs": {"bucket": {"name": bucket},
                                 "object": {"key": key, "versionId": version,
                                            "size": size}}}]}


def _payload(**overrides) -> dict:
    payload = {
        "change_id": "cx2", "source": "fixture", "region": "demo",
        "asset": "X", "from_version": 1, "to_version": 2,
        "effective_at": "2026-12-12T00:00:00+08:00",
        "available_at": "2026-12-12T00:30:00+08:00",
        "reason": "valid_area", "remove_valid": ["x3", "x4"],
    }
    payload.update(overrides)
    return payload


def _process(event: dict, store: Store, buckets=(BUCKET,)) -> dict:
    return handler.process_event(event, allowed_buckets=set(buckets),
                                 get_object=store.get, put_object=store.put_object)


def run(out: Path) -> dict:
    rows: list[dict] = []

    def record(case: str, expected: str, result: dict, *, note: str = "") -> None:
        status = str(result.get("status"))
        reason = str(result.get("reason") or "")
        passed = (status, reason) == tuple(expected.split(":", 1)) if ":" in expected \
            else status == expected
        rows.append({"source": "cloud/fg_revision/handler.process_event",
                     "env": "local_offline", "case": case,
                     "expected": expected, "status": status, "reason": reason,
                     "normalized_key": result.get("normalized_key"),
                     "error_type": result.get("error_type"),
                     "passed": passed, "note": note})

    store = Store()
    body = json.dumps(_payload(), ensure_ascii=False).encode("utf-8")
    store.put(KEY, body, "v1")
    record("normal", "accepted", _process(_event(), store))
    record("duplicate_same_version", "accepted",
           _process(_event(version="v1"), store),
           note="同内容同版本重投：规范化键相同，可安全重试")
    record("missing_object_version", "ignored:missing_object_version",
           _process(_event(version=""), store))
    record("illegal_bucket", "ignored:bucket_not_allowed",
           _process(_event(bucket="prod-private"), store))
    record("illegal_key_prefix", "ignored:out_of_scope_key",
           _process(_event(key="exports/2026/cx2.json"), store))
    record("not_object_created", "ignored:not_object_created",
           _process(_event(name="ObjectRemoved:Delete"), store))
    store.objects[(BUCKET, KEY, "bad")] = b"{not-json"
    record("corrupt_json", "quarantined:bad_json",
           _process(_event(version="bad"), store))
    store.objects[(BUCKET, KEY, "big")] = b"x" * (handler.MAX_BYTES + 1)
    record("oversized_object", "ignored:object_too_large",
           _process(_event(version="big", size=handler.MAX_BYTES + 1), store))

    class Flaky(Store):
        def __init__(self):
            super().__init__()
            self.fail = True

        def get(self, bucket, key, version):
            if self.fail:
                raise OSError("simulated read failure")
            return super().get(bucket, key, version)

    flaky = Flaky()
    flaky.put(KEY, body, "v1")
    failed = _process(_event(), flaky)
    record("read_failure", "quarantined:read_failed", failed,
           note="只记录错误类型，不记录原始异常文本")
    flaky.fail = False
    record("retry_after_failure", "accepted", _process(_event(), flaky))

    delivery = out / "event_delivery.jsonl"
    if delivery.exists():
        for line in delivery.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            row.setdefault("source", "scripts/run_revision_delivery.py")
            row.setdefault("env", "local_offline")
            row["passed"] = row.get("ingest_status") in (
                "ok", "duplicate_ignored", "wait_predecessor")
            rows.append(row)

    with (out / "local.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    handler_rows = [row for row in rows if row.get("source", "").startswith("cloud/")]
    summary = {
        "cases": len(handler_rows),
        "passed": sum(1 for row in handler_rows if row.get("passed")),
        "all_passed": all(row.get("passed") for row in handler_rows),
        "delivery_rows": len(rows) - len(handler_rows),
        "env": "local_offline",
    }
    (out / "local_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    summary = run(Path(args.out))
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
