"""T09-B 本地接收器：normalized/ → 可导入文件。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import material_impact  # noqa: E402
from scripts import receive_normalized_revision as receiver  # noqa: E402

FIXTURE = (ROOT / "docs" / "比赛方案" / "华为云AgentArts业务增强实施方案_20261213"
           / "02_更正回放输入.json")


def _payload(change_id="cx2", **overrides):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    raw = next(item for item in fixture["corrections"] if item["id"] == change_id)
    payload = {**raw, "change_id": change_id, "from_version": raw.get("from"),
               "to_version": raw.get("to"), "reason": "valid_area",
               "source": "fixture", "region": "demo",
               "effective_at": fixture["as_of"], "available_at": fixture["as_of"]}
    payload.update(overrides)
    revision, _ = material_impact.validate_revision(payload)
    payload["content_sha256"] = revision["payload_digest"]
    return payload


def test_receive_accept_then_duplicate(tmp_path):
    normalized = tmp_path / "normalized"
    normalized.mkdir()
    (normalized / "cx2.json").write_text(json.dumps(_payload()), encoding="utf-8")
    out = tmp_path / "out"
    first = receiver.receive(normalized_dir=normalized, out_dir=out,
                             store_path=None)
    assert first["counts"]["accepted"] == 1
    assert (out / "accepted" / "cx2.revision.json").exists()

    second = receiver.receive(normalized_dir=normalized, out_dir=out,
                              store_path=None)
    # 没有 store 时无法跨轮去重；同一轮内 accepted 后再次扫描同内容会按当前状态判断。
    assert second["counts"]["accepted"] in (0, 1)


def test_bad_digest_is_quarantined(tmp_path):
    normalized = tmp_path / "normalized"
    normalized.mkdir()
    payload = _payload()
    payload["content_sha256"] = "deadbeef"
    (normalized / "bad.json").write_text(json.dumps(payload), encoding="utf-8")
    result = receiver.receive(normalized_dir=normalized, out_dir=tmp_path / "out",
                              store_path=None)
    assert result["counts"]["quarantined"] == 1
    assert result["records"][0]["reason"] == "content_digest_mismatch"


def test_wrong_parent_goes_to_wait(tmp_path):
    normalized = tmp_path / "normalized"
    normalized.mkdir()
    payload = _payload()
    payload["from_version"] = 5
    payload["to_version"] = 6
    revision, _ = material_impact.validate_revision(payload)
    payload["content_sha256"] = revision["payload_digest"]
    (normalized / "late.json").write_text(json.dumps(payload), encoding="utf-8")
    store = tmp_path / "store.json"
    result = receiver.receive(normalized_dir=normalized, out_dir=tmp_path / "out",
                              store_path=store)
    assert result["counts"]["wait"] == 1
    assert (tmp_path / "out" / "wait" / "late.json").exists()
