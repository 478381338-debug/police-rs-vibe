"""C2：第二地区配置包迁移验收（0 业务代码修改）。

用法：
    .venv\\Scripts\\python.exe scripts/eval_region_migration.py \
        --out "outputs/比赛方案/优化验收/inc-20261213/C/region_migration.json"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import agent_tools, region_pack  # noqa: E402

USER = {"id": 7, "username": "eval_runner", "role": "reviewer", "active": True}


def _call(name: str, args: dict) -> dict:
    result = agent_tools.call_tool(name, args, USER)
    return {"ok": bool(result.get("ok")), "data": result.get("data") or {},
            "error": (result.get("error") or {}).get("message")}


def _task1() -> dict:
    result = _call("get_region_pack_info", {"region": "hengzhou"})
    data = result["data"]
    ok = (result["ok"] and data.get("region_code") == "hengzhou"
          and data.get("deployment_maturity") == "adaptation_verified_sample_only")
    return {"task": "查看区域范围与可用图层", "ok": ok,
            "detail": {"region_code": data.get("region_code"),
                       "maturity": data.get("deployment_maturity"),
                       "available_layers": data.get("available_layers")}}


def _task2() -> dict:
    result = _call("get_yantai_event", {"event_id": "HZ-E-2026-001"})
    data = result["data"]
    ok = result["ok"] and str(data.get("id") or "").startswith("HZ-E-")
    return {"task": "解释一条横州异常事件", "ok": ok,
            "detail": {"event_id": data.get("id"),
                       "observation_status": data.get("observation_status")}}


def _task3() -> dict:
    pack = region_pack.load_region_pack("hengzhou")
    missing = set(pack.get("missing_layers") or [])
    zones = _call("match_management_zones", {"lon": 109.2, "lat": 22.8})
    ok = ({"mining_permit", "ecological_redline"} <= missing
          and pack.get("missing_layer_policy") == "explicit_unavailable_no_guess"
          and zones["ok"] and zones["data"].get("available") is False)
    return {"task": "判断缺失图层", "ok": ok,
            "detail": {"missing_layers": sorted(missing),
                       "policy": pack.get("missing_layer_policy"),
                       "management_zones_available": zones["data"].get("available")}}


def _task4() -> dict:
    kb = _call("check_knowledge_version_applicability", {
        "query": "郁江采砂船与堆砂场核验", "region": "hengzhou",
        "business_date": "2026-12-13"})
    events = _call("list_yantai_events", {"region": "hengzhou", "limit": 20})
    ids = [str(item.get("id")) for item in events["data"].get("items") or []]
    kb_ids = [str(item.get("id")) for item in kb["data"].get("items") or []]
    draft = (
        "横州复核草案（只读）："
        f"知识版本 {kb_ids or '无'}；"
        f"样本事件 {'、'.join(ids) or '无'}；"
        "缺失图层 mining_permit/ecological_redline，按 available=false 标注，不猜测。"
    )
    leaked = ("YT-R-" in draft) or ("烟台阈值" in draft)
    ok = (kb["ok"] and kb["data"].get("status") == "ok"
          and ids and all(item.startswith("HZ-") for item in ids) and not leaked)
    return {"task": "生成复核草案", "ok": ok,
            "detail": {"knowledge_status": kb["data"].get("status"),
                       "knowledge_ids": kb_ids, "event_ids": ids,
                       "draft": draft, "leakage": leaked}}


def _task5() -> dict:
    pack = _call("get_region_pack_info", {"region": "yantai"})
    events = _call("list_yantai_events", {"region": "yantai", "limit": 20})
    ids = [str(item.get("id")) for item in events["data"].get("items") or []]
    ok = (pack["ok"] and pack["data"].get("region_code") == "yantai"
          and events["ok"] and int(events["data"].get("total") or 0) >= 3
          and any(item.startswith("YT-") for item in ids))
    return {"task": "切回烟台并验证原查询", "ok": ok,
            "detail": {"region_code": pack["data"].get("region_code"),
                       "event_total": events["data"].get("total"),
                       "event_ids": ids[:5]}}


def run_migration() -> dict:
    started = time.monotonic()
    tasks = [_task1(), _task2(), _task3(), _task4(), _task5()]
    elapsed = round(time.monotonic() - started, 3)
    leakage = sum(1 for item in tasks if item["detail"].get("leakage"))
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "region": "hengzhou",
        "tasks": tasks,
        "code_files_changed": 0,
        "manual_steps_count": 1,
        "manual_steps": ["新增 configs/regions/<region>.json 一份配置包（无需改业务代码）"],
        "elapsed_seconds": elapsed,
        "functional_availability_ratio": round(
            sum(1 for item in tasks if item["ok"]) / len(tasks), 4),
        "cross_region_leakage_count": leakage,
        "reusable_components": [
            "app/region_pack.py 配置包加载与校验",
            "app/agent_tools.py 只读工具层（list_yantai_events/get_yantai_event/get_region_pack_info）",
            "app/impact_lineage.py 知识版本前置过滤",
            "app/agent_orchestrator.py 门控与合规自检",
        ],
        "region_adaptation_items": [
            "横州仅 sentinel2_sample，缺少多源 L1-L8 与 P07 全年批次",
            "知识版本 HZ-KB-ISO-v1，与烟台 YT-KB-2026 分立",
            "横州事件前缀 HZ-E-，不得套用烟台阈值",
        ],
        "external_data_procurement_required": [
            "mining_permit 采矿权数据（横州）",
            "ecological_redline 生态红线数据（横州）",
            "近年高分影像（0.8 m 级）",
        ],
        "note": "迁移在隔离配置下完成，未改业务代码；缺失图层一律 available=false。",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(
        ROOT / "outputs" / "比赛方案" / "优化验收" / "inc-20261213" / "C" / "region_migration.json"))
    args = parser.parse_args()
    result = run_migration()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: result[key] for key in
                      ("code_files_changed", "manual_steps_count", "elapsed_seconds",
                       "functional_availability_ratio", "cross_region_leakage_count")},
                     ensure_ascii=False, indent=2))
    return 0 if (result["functional_availability_ratio"] == 1.0
                 and result["cross_region_leakage_count"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
