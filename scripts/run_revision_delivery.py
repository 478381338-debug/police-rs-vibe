"""C07 事件投递演练：本地对象存储 + 函数处理 + C02 入库 + 工作台可见。

用法：
    .venv\\Scripts\\python.exe scripts/run_revision_delivery.py --out <目录>

记录四个时间点：上传、函数完成、入库、工作台可见；并关联
change_id → 对象版本 → 函数请求号 → 待核记录。云端触发器未部署，本演练不代表云端已通。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402
from cloud.fg_revision import handler  # noqa: E402

PLAN = ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
BUCKET = "demo-material-incoming"


class MemoryObjectStore:
    def __init__(self):
        self.objects: dict[tuple[str, str, str], bytes] = {}
        self.puts: list[tuple[str, str]] = []

    def put(self, key: str, body: bytes, version: str) -> None:
        self.objects[(BUCKET, key, version)] = body

    def get(self, bucket: str, key: str, version: str):
        return self.objects.get((bucket, key, version))

    def put_object(self, bucket: str, key: str, body: bytes) -> None:
        self.puts.append((bucket, key))
        self.objects[(bucket, key, "out")] = body


def _event(key: str, version: str, size: int) -> dict:
    return {"Records": [{"eventName": "ObjectCreated:Put",
                         "obs": {"bucket": {"name": BUCKET},
                                 "object": {"key": key, "versionId": version,
                                            "size": size}}}]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "outputs" / "比赛方案" / "优化验收"
                                             / "cloud-20261213-192308" / "C07"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    fixture = json.loads((PLAN / "02_更正回放输入.json").read_text(encoding="utf-8"))
    corrections = {item["id"]: item for item in fixture["corrections"]}
    events = fixture["events"]
    index = material_impact.build_impact_index({
        "business_run_id": fixture.get("batch"), "region": "demo",
        "as_of": fixture.get("as_of"), "events": events})
    store_path = out / "store.json"
    if store_path.exists():
        store_path.unlink()  # 每次演练从空状态开始，避免上次结果冒充本次
    store = material_impact.ImpactStore(store_path)
    objects = MemoryObjectStore()

    def payload(change_id: str) -> dict:
        raw = corrections[change_id]
        return {
            **raw,
            "change_id": raw.get("change_id") or raw.get("id"),
            "from_version": raw.get("from_version", raw.get("from")),
            "to_version": raw.get("to_version", raw.get("to")),
            "reason": "valid_area", "source": "fixture", "region": "demo",
            "effective_at": fixture.get("as_of"),
            "available_at": fixture.get("as_of"),
        }

    deliveries = [("cx3", "I11"), ("cx2", "I11"), ("cx2", "I02")]
    rows = []
    for change_id, sequence in deliveries:
        body = json.dumps(payload(change_id), ensure_ascii=False).encode("utf-8")
        key = f"incoming/demo/X/{change_id}.revision.json"
        version = f"v-{uuid.uuid4().hex[:8]}"
        uploaded = time.time()
        objects.put(key, body, version)
        function_ts = time.time()
        receipt = handler.process_event(
            _event(key, version, len(body)),
            allowed_buckets={BUCKET},
            get_object=objects.get,
            put_object=objects.put_object)
        request_id = uuid.uuid4().hex[:12]
        ingest = store.ingest(payload(change_id), index=index)
        stored = time.time()
        visible = store.impact(change_id)
        rows.append({
            "sequence": sequence,
            "change_id": change_id,
            "object_key": key,
            "object_version": version,
            "function_request_id": request_id,
            "function_status": receipt["status"],
            "function_reason": receipt.get("reason"),
            "normalized_key": receipt.get("normalized_key"),
            "ingest_status": ingest["status"],
            "reconciled_change_ids": [item.get("change_id")
                                      for item in ingest.get("reconciled") or []],
            "visible_event_ids": visible["review_event_ids"],
            "upload_ts": round(uploaded, 3),
            "function_ts": round(function_ts, 3),
            "store_ts": round(stored, 3),
            "visible_ts": round(time.time(), 3),
            "reviews": len(store.state["alerts"]),
        })
    store.save()
    (out / "event_delivery.jsonl").write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8")
    (out / "event_delivery_summary.json").write_text(json.dumps({
        "schema": "event-delivery-v1",
        "synthetic": True,
        "cloud_trigger": "not_deployed",
        "buckets": [BUCKET],
        "deliveries": len(rows),
        "accepted": sum(1 for row in rows if row["function_status"] == "accepted"),
        "duplicate_ingest": sum(1 for row in rows if row["ingest_status"] == "duplicate_ignored"),
        "output_prefixes": sorted({str(row.get("normalized_key") or "").split("/")[0]
                                   for row in rows if row.get("normalized_key")}),
        "object_count": len(objects.objects),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"deliveries": len(rows), "out": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
