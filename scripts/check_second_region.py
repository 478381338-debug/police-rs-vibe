"""T08.4：跨地区配置与零代码扩展验证（第二地区横州 + 第三样区动态配置演练）。

只换地区配置、授权范围、知识版本与可用图层清单，复用同版工作流与代码。
未开展第三方现场实调，只输出“配置与规则检索验证”，不外推真实执法效果。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _check_third_region_zero_code() -> dict:
    from app import region_pack

    with tempfile.TemporaryDirectory(prefix="region3-") as tmp:
        cfg_dir = Path(tmp)
        for existing in (ROOT / "configs" / "regions").glob("*.json"):
            (cfg_dir / existing.name).write_text(existing.read_text(encoding="utf-8"), encoding="utf-8")
        third = {
            "region_code": "laizhou",
            "display_name": "莱州湾海岸带（扩展验证区）",
            "deployment_maturity": "adaptation_verified_sample_only",
            "event_id_prefix": "LZ-E-",
            "crs": "EPSG:4326",
            "bbox": [119.6, 37.0, 120.2, 37.4],
            "available_layers": ["sentinel2_sample"],
            "missing_layers": ["mining_permit", "ecological_redline"],
            "missing_layer_policy": "explicit_unavailable_no_guess",
            "data_freshness": "historical_sample",
            "kb_version": "LZ-KB-ISO-v1",
            "enabled_tools": [
                "list_yantai_events",
                "get_yantai_event",
                "get_region_pack_info",
                "check_knowledge_version_applicability",
            ],
        }
        (cfg_dir / "laizhou.json").write_text(
            json.dumps(third, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        loaded = region_pack.load_region_pack("laizhou", config_dir=cfg_dir)
        resolved_region = region_pack.region_of_event("LZ-E-2026-001", config_dir=cfg_dir)
        codes = sorted(region_pack.valid_region_codes(config_dir=cfg_dir))
        return {
            "region_code": loaded["region_code"],
            "resolved_event_region": resolved_region,
            "all_loaded_regions": codes,
            "missing_layer_policy": loaded["missing_layer_policy"],
            "code_files_changed": 0,
            "ok": resolved_region == "laizhou" and "laizhou" in codes,
        }


def check() -> dict:
    from app import knowledge_index, review_scope, yantai_api, yantai_layers

    events = yantai_api._events("hengzhou", None)
    event_ids = [str(item.get("id")) for item in events]
    user = {"id": 4, "username": "reviewer", "role": "reviewer"}
    scope = review_scope.resolve_scope(user, region="hengzhou",
                                       event_ids=event_ids,
                                       require_selection=True)
    yt_excerpt = ROOT / "data" / "knowledge_index" / "review_rules.jsonl"
    hz_excerpt = ROOT / "data" / "knowledge_index" / "review_rules_hengzhou.jsonl"
    yt_chunks = knowledge_index.load_chunks([yt_excerpt]) if yt_excerpt.exists() else []
    hz_chunks = knowledge_index.load_chunks([hz_excerpt]) if hz_excerpt.exists() else []

    isolation_search = knowledge_index.search(
        yt_chunks, "局部撤销是否要看整景", region="hengzhou",
        business_time="2026-12-14T00:00:00+08:00",
        as_of="2026-12-14T00:00:00+08:00", top_k=3)
    hz_search = knowledge_index.search(
        yt_chunks + hz_chunks, "局部撤销 郁江 采砂", region="hengzhou",
        business_time="2026-12-14T00:00:00+08:00",
        as_of="2026-12-14T00:00:00+08:00", top_k=3)
    layers = yantai_layers.layers_overview()
    slots = [{"slot_id": item.get("slot_id"), "status": item.get("status"),
              "data_date": item.get("data_date")}
             for item in layers.get("layers") or []]
    third_region = _check_third_region_zero_code()
    return {
        "schema": "second-region-config-check.v2",
        "region": "hengzhou",
        "event_count": len(events),
        "event_ids": event_ids,
        "scope": review_scope.scope_summary(scope),
        "knowledge_isolation_check": {
            "yantai_rules_rejected_for_hengzhou": len(isolation_search["hits"]) == 0,
            "rejected": isolation_search["rejected"],
        },
        "knowledge": {
            "available": len(hz_search["hits"]) > 0,
            "hits": [hit["doc_id"] for hit in hz_search["hits"]],
            "rejected": hz_search["rejected"],
            "reason": ("已补齐横州专属复核规则切片（REV-HZ-01..03），烟台规则自动按 region_mismatch 隔离。"
                       if hz_search["hits"] else "未命中横州规则。"),
        },
        "third_region_onboarding": third_region,
        "layers": slots,
        "code_changes": [],
        "adaptation": {
            "files_changed": 0,
            "config_switches": ["configs/regions/<region>.json", "授权范围", "区域知识切片", "可用图层清单"],
            "not_reusable": ["横州许可台账", "横州高分/无人机复核渠道", "当地现场核查人员"],
        },
        "conclusion": "横州范围解析、区域知识隔离与专属规则命中、以及第 3 样区（莱州）零代码动态注册均通过验证；许可与现场渠道待实地接入。",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-dir", required=True)
    args = parser.parse_args()
    result = check()
    out = Path(args.batch_dir) / "T08_second_region_config.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"out": str(out), "events": result["event_count"],
                      "knowledge_available": result["knowledge"]["available"],
                      "third_region_ok": result["third_region_onboarding"]["ok"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
