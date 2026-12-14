"""C：区域配置包加载、缺失图层边界与无代码迁移。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import agent_tools, cache, region_pack

ROOT = Path(__file__).resolve().parents[1]
USER = {"id": 7, "username": "tester", "role": "reviewer", "active": True}


@pytest.fixture(autouse=True)
def isolate_cache(monkeypatch):
    monkeypatch.setattr(cache, "_MEM", {})


def test_region_packs_validate():
    for code in ("yantai", "hengzhou"):
        pack = region_pack.load_region_pack(code)
        assert pack["region_code"] == code
        assert region_pack.validate_region_pack(pack) == []
        assert pack["missing_layer_policy"] == "explicit_unavailable_no_guess"


def test_hengzhou_pack_is_adaptation_sample_only():
    pack = region_pack.load_region_pack("hengzhou")
    assert pack["deployment_maturity"] == "adaptation_verified_sample_only"
    assert pack["event_id_prefix"] == "HZ-E-"
    assert pack["available_layers"] == ["sentinel2_sample"]
    assert {"mining_permit", "ecological_redline"} <= set(pack["missing_layers"])


def test_list_region_packs():
    codes = {item["region_code"] for item in region_pack.list_region_packs()}
    assert {"yantai", "hengzhou"} <= codes


def test_invalid_pack_rejected(tmp_path):
    bad = {
        "region_code": "bad", "display_name": "bad", "deployment_maturity": "unknown",
        "event_id_prefix": "XX-", "crs": "EPSG:4326", "bbox": [1, 2, 1, 4],
        "available_layers": [], "missing_layers": [], "missing_layer_policy": "guess",
        "data_freshness": "x", "kb_version": "x", "enabled_tools": [],
    }
    errors = region_pack.validate_region_pack(bad)
    assert any("bbox" in item for item in errors)
    assert any("deployment_maturity" in item for item in errors)
    assert any("missing_layer_policy" in item for item in errors)


def test_get_region_pack_info_tool():
    result = agent_tools.call_tool("get_region_pack_info", {"region": "hengzhou"}, USER)
    assert result["ok"]
    data = result["data"]
    assert data["region_code"] == "hengzhou"
    assert data["available"] is True
    assert data["boundary"]


def test_event_tools_attach_region_pack_boundary():
    listed = agent_tools.call_tool(
        "list_yantai_events", {"region": "hengzhou", "limit": 5}, USER)
    assert listed["ok"]
    pack = listed["data"]["region_pack"]
    assert pack["region_code"] == "hengzhou"
    assert "mining_permit" in pack["missing_layers"]
    single = agent_tools.call_tool(
        "get_yantai_event", {"event_id": "HZ-E-2026-001"}, USER)
    assert single["ok"]
    assert single["data"]["region_pack"]["region_code"] == "hengzhou"


def test_missing_layers_are_explicitly_unavailable():
    zones = agent_tools.call_tool(
        "match_management_zones", {"lon": 109.2, "lat": 22.8}, USER)
    assert zones["ok"]
    assert zones["data"]["available"] is False


def test_migration_script_runs_without_code_changes():
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    import eval_region_migration

    result = eval_region_migration.run_migration()
    assert result["code_files_changed"] == 0
    assert result["manual_steps_count"] == 1
    assert result["functional_availability_ratio"] == 1.0
    assert result["cross_region_leakage_count"] == 0
    assert all(item["ok"] for item in result["tasks"])


def test_yantai_pack_still_serves_original_queries():
    pack = agent_tools.call_tool("get_region_pack_info", {"region": "yantai"}, USER)
    assert pack["ok"]
    events = agent_tools.call_tool("list_yantai_events", {"region": "yantai"}, USER)
    assert events["ok"]
    assert int(events["data"]["total"]) >= 3
    assert any(str(item.get("id", "")).startswith("YT-")
               for item in events["data"]["items"])


def test_dynamic_third_region_pack_without_code_changes(tmp_path):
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
        "enabled_tools": ["list_yantai_events", "get_yantai_event", "get_region_pack_info"],
    }
    (tmp_path / "laizhou.json").write_text(json.dumps(third, ensure_ascii=False), encoding="utf-8")
    assert region_pack.validate_region_pack(third) == []
    assert region_pack.region_of_event("LZ-E-2026-001", config_dir=tmp_path) == "laizhou"
    assert "laizhou" in region_pack.valid_region_codes(config_dir=tmp_path)
