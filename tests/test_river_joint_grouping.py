"""方案4 跨河段会商：拓扑门、解释模板、AgentArts 引用校验与人工版本。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import case_store, db, river_event_grouping as grouping


def _topology(verified: bool = True, barrier_status: str = "none",
              flows: dict[str, str] | None = None) -> dict:
    reaches = []
    for index in range(1, 5):
        reach_id = f"R{index:02d}"
        reaches.append({
            "reach_id": reach_id,
            "name": f"测试河段{index}",
            "order": index,
            "flow_state": (flows or {}).get(reach_id, "downstream"),
            "adjacent_ids": [x for x in (f"R{index - 1:02d}" if index > 1 else None,
                                          f"R{index + 1:02d}" if index < 4 else None) if x],
            "barrier_ids": [],
            "barrier_status": barrier_status,
            "near_confluence": False,
            "geometry": {"type": "LineString",
                         "coordinates": [[121.0 + index * 0.01, 37.0],
                                         [121.01 + index * 0.01, 37.01]]},
        })
    payload = {
        "network_version": "test-topo-v1" if verified else "test-topo-draft",
        "river_id": "R-TEST",
        "river_name": "测试河",
        "verification": {
            "status": "verified" if verified else "draft",
            "verified_by": "测试" if verified else None,
        },
        "barrier_status": barrier_status,
        "tributary_status": "none",
        "flow": {"state": "downstream", "verified": verified},
        "reaches": reaches,
        "candidate_assignments": {},
        "source": {"snap_m": 400},
    }
    return grouping.normalise_topology(payload, Path("test_topology.json"))


def _obs(candidate_id: str, reach_id: str | None, *, scene: str = "S1",
         captured: str = "2026-12-03", subtype: str = "C1_algae",
         valid: float = 0.99, rain: float | None = None) -> dict:
    return {
        "candidate_id": candidate_id,
        "reach_id": reach_id,
        "sensor": "Sentinel-2",
        "captured_at": captured,
        "scene_id": scene,
        "valid_ratio": valid,
        "phenotype_tag": subtype,
        "target": "water_anomaly",
        "tier": "二级",
        "area_ha": 0.1,
        "rank_score": 70.0,
        "rain_7d_mm": rain,
        "center_lonlat": [121.0, 37.0],
        "snap_m": 10.0,
        "weak": valid < 0.6,
        "observation_status": "valid",
        "geometry": None,
    }


class GroupingGateTest(unittest.TestCase):
    def test_adjacent_same_scene_merges(self):
        topology = _topology()
        groups, blocked, _ = grouping._same_scene_groups(
            [_obs("C1", "R01"), _obs("C2", "R02")], topology, strict=True)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["relation_state"], "co_occurrence_same_scene")
        self.assertIn("C1", [x["candidate_id"] for x in groups[0]["members"]])
        self.assertEqual(blocked, [])

    def test_missing_middle_reach_does_not_chain(self):
        topology = _topology()
        groups, _, _ = grouping._same_scene_groups(
            [_obs("C1", "R01"), _obs("C2", "R03")], topology, strict=True)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(len(group["members"]) == 1 for group in groups))

    def test_barrier_blocks_cross_reach_merge(self):
        topology = _topology(barrier_status="present")
        groups, blocked, _ = grouping._same_scene_groups(
            [_obs("C1", "R01"), _obs("C2", "R02")], topology, strict=True)
        self.assertEqual(len(groups), 2)
        self.assertTrue(blocked)
        self.assertEqual(blocked[0]["reason"], "gate_or_barrier_present")

    def test_tributary_flow_blocks_merge(self):
        topology = _topology(flows={"R02": "tributary"})
        groups, blocked, _ = grouping._same_scene_groups(
            [_obs("C1", "R01"), _obs("C2", "R02")], topology, strict=True)
        self.assertEqual(len(groups), 2)
        self.assertTrue(any("tributary" in item["reason"] for item in blocked))

    def test_unverified_strict_single_reach(self):
        topology = _topology(verified=False)
        groups, _, _ = grouping._same_scene_groups(
            [_obs("C1", "R01"), _obs("C2", "R02")], topology, strict=True)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(g["relation_state"] == "topology_unverified"
                            for g in groups))

    def test_unverified_provisional_can_suggest(self):
        topology = _topology(verified=False, barrier_status="unknown")
        with mock.patch.dict(os.environ,
                             {"POLICE_RIVER_TOPOLOGY_MODE": "provisional"}):
            groups, _, _ = grouping._same_scene_groups(
                [_obs("C1", "R01"), _obs("C2", "R02")], topology, strict=False)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["relation_state"], "co_occurrence_same_scene")

    def test_multi_window_without_second_window_waits(self):
        topology = _topology()
        groups = grouping._multi_window_groups(
            [_obs("C1", "R01"), _obs("C2", "R02")], topology, 5, 21, strict=True)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(g["relation_state"] == "waiting_observation"
                            for g in groups))


class HypothesisTest(unittest.TestCase):
    def test_rain_and_algae_hypotheses_use_valid_refs(self):
        topology = _topology()
        observations = [
            _obs("C1", "R01", subtype="C1_algae", rain=35.0),
            _obs("C2", "R02", subtype="C1_algae", rain=35.0),
        ]
        chain = grouping._reach_chain(topology, ["R01", "R02"])
        items, for_refs, against_refs, missing_refs = grouping._build_hypotheses(
            observations, chain, topology, "co_occurrence_same_scene")
        by_key = {item["key"]: item for item in items}
        self.assertEqual(by_key["algae_bloom"]["status"], "supported")
        self.assertEqual(by_key["rain_runoff"]["status"], "insufficient")
        self.assertTrue(all(ref.startswith(("candidate:", "reach:", "topology:", "scene:"))
                            for ref in for_refs + against_refs))
        self.assertTrue(all(ref.startswith("missing:") for ref in missing_refs))

    def test_turbid_rain_supported(self):
        topology = _topology()
        observations = [
            _obs("C1", "R01", subtype="C2_turbidity", rain=40.0),
            _obs("C2", "R02", subtype="C2_turbidity", rain=40.0),
        ]
        chain = grouping._reach_chain(topology, ["R01", "R02"])
        items, _, _, _ = grouping._build_hypotheses(
            observations, chain, topology, "co_occurrence_same_scene")
        by_key = {item["key"]: item for item in items}
        self.assertEqual(by_key["rain_runoff"]["status"], "supported")
        self.assertIn("missing:rain_gauge_record",
                      by_key["rain_runoff"]["missing_refs"])

    def test_weak_observation_flags_image_artifact(self):
        topology = _topology()
        observations = [_obs("C1", "R01", valid=0.3),
                        _obs("C2", "R02", valid=0.3)]
        chain = grouping._reach_chain(topology, ["R01", "R02"])
        items, _, _, _ = grouping._build_hypotheses(
            observations, chain, topology, "co_occurrence_same_scene")
        by_key = {item["key"]: item for item in items}
        self.assertEqual(by_key["image_artifact"]["status"], "supported")
        self.assertEqual(by_key["image_artifact"]["support_refs"],
                         ["candidate:C1", "candidate:C2"])


class AgentContractTest(unittest.TestCase):
    def test_invalid_refs_fall_back_to_rule_template(self):
        topology = _topology()
        observations = [_obs("C1", "R01", rain=40.0),
                        _obs("C2", "R02", rain=40.0, subtype="C2_turbidity")]
        draft = grouping._make_draft(
            "run-test", {"members": observations,
                         "relation_state": "co_occurrence_same_scene",
                         "blocked_pairs": []},
            topology, "same_scene", strict=True,
            window={"mode": "same_scene"})

        class FakeResult:
            answer = json.dumps({"hypotheses": [{
                "key": "rain_runoff", "status": "supported",
                "support_refs": ["candidate:NOT_A_MEMBER"],
                "against_refs": [], "missing_refs": []}]})
            run_id = "AR-1"
            latency_ms = 12
            tool_trace = []
            contract = "messages"

        with mock.patch.object(grouping_module(), "remote_configured",
                               return_value=True), \
                mock.patch.object(grouping_module(), "call_runtime",
                                  return_value=FakeResult()):
            enriched = grouping._enrich_with_agent(
                draft, topology, {"id": 1, "display_name": "测试", "role": "admin"},
                use_agentarts=True)
        self.assertEqual(enriched["execution_source"], "rule_fallback")
        self.assertTrue(enriched["agent_error"])

    def test_valid_agent_hypothesis_is_adopted(self):
        topology = _topology()
        observations = [_obs("C1", "R01", rain=40.0),
                        _obs("C2", "R02", rain=40.0, subtype="C2_turbidity")]
        draft = grouping._make_draft(
            "run-test", {"members": observations,
                         "relation_state": "co_occurrence_same_scene",
                         "blocked_pairs": []},
            topology, "same_scene", strict=True,
            window={"mode": "same_scene"})

        class FakeResult:
            answer = json.dumps({"hypotheses": [{
                "key": "rain_runoff", "status": "supported",
                "support_refs": ["candidate:C1", "candidate:C2"],
                "against_refs": [], "missing_refs": ["missing:rain_gauge_record"],
                "note": "先查雨量站。"}]})
            run_id = "AR-2"
            latency_ms = 20
            tool_trace = [{"tool": "get_river_observations"}]
            contract = "messages"

        with mock.patch.object(grouping_module(), "remote_configured",
                               return_value=True), \
                mock.patch.object(grouping_module(), "call_runtime",
                                  return_value=FakeResult()):
            enriched = grouping._enrich_with_agent(
                draft, topology, {"id": 1, "display_name": "测试", "role": "admin"},
                use_agentarts=True)
        self.assertEqual(enriched["execution_source"], "agentarts_runtime")
        rain = next(item for item in enriched["hypotheses"]
                    if item["key"] == "rain_runoff")
        self.assertEqual(rain["source"], "agentarts")
        self.assertEqual(rain["agent_run_id"] if "agent_run_id" in rain else
                         enriched["agent_run_id"], "AR-2")


def grouping_module():
    from app import agent_runtime

    return agent_runtime


class StoreReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="river-joint-"))
        self.old = {"db": db.DB_PATH, "instance": case_store.INSTANCE,
                    "evidence": case_store.EVIDENCE_DIR,
                    "topology": grouping.TOPOLOGY_DIR}
        db.DB_PATH = self.tmp / "police.db"
        case_store.INSTANCE = self.tmp / "instance"
        case_store.EVIDENCE_DIR = case_store.INSTANCE / "evidence"
        case_store.init_db()
        grouping.TOPOLOGY_DIR = self.tmp / "topology"
        grouping.TOPOLOGY_DIR.mkdir()

    def tearDown(self):
        db.DB_PATH = self.old["db"]
        case_store.INSTANCE = self.old["instance"]
        case_store.EVIDENCE_DIR = self.old["evidence"]
        grouping.TOPOLOGY_DIR = self.old["topology"]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _draft(self, verified: bool = True):
        topology = _topology(verified=verified)
        observations = [_obs("C1", "R01"), _obs("C2", "R02")]
        draft = grouping._make_draft(
            "run-review", {"members": observations,
                           "relation_state": "co_occurrence_same_scene",
                           "blocked_pairs": []},
            topology, "same_scene", strict=True,
            window={"mode": "same_scene"})
        return grouping._persist(draft)

    def test_accept_edit_split_and_idempotency(self):
        draft = self._draft()
        actor = {"id": 1, "display_name": "审核员", "role": "reviewer"}
        accepted = grouping.record_review(actor, draft["event_id"], "accept",
                                          reason="核对同景共现")
        self.assertEqual(accepted["event"]["status"], "Confirmed")
        again = grouping.record_review(actor, draft["event_id"], "accept",
                                       reason="重复", idempotency_key="k1")
        duplicate = grouping.record_review(actor, draft["event_id"], "accept",
                                           reason="重复", idempotency_key="k1")
        self.assertFalse(again["review"].get("idempotent"))
        self.assertTrue(duplicate["review"].get("idempotent"))
        edited = grouping.record_review(
            actor, draft["event_id"], "edit",
            {"members_remove": ["C1"]}, reason="去掉一个图斑")
        self.assertEqual(edited["event"]["status"], "Revised")
        self.assertEqual(edited["event"]["version"], 2)
        self.assertEqual(edited["event"]["members"], ["C2"])
        with self.assertRaises(ValueError):
            grouping.record_review(
                actor, draft["event_id"], "split",
                {"split_groups": [["C2"]]}, reason="拆组")

    def test_accept_blocked_for_unverified_topology(self):
        draft = self._draft(verified=False)
        actor = {"id": 1, "display_name": "审核员", "role": "reviewer"}
        with self.assertRaises(ValueError):
            grouping.record_review(actor, draft["event_id"], "accept",
                                   reason="未核定拓扑")

    def test_topology_verify_promotes_draft(self):
        payload = {
            "network_version": "test-topo-draft",
            "river_id": "R-TEST",
            "verification": {"status": "draft"},
            "barrier_status": "unknown",
            "reaches": list(_topology(verified=False)["reaches"].values()),
        }
        path = grouping.TOPOLOGY_DIR / "draft.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        actor = {"id": 1, "display_name": "GIS审核员", "role": "admin"}
        verified = grouping.verify_topology_file(
            "test-topo-draft", actor, confirm_flow=True, confirm_split=True,
            confirm_assignment=True, barriers="none", tributaries="none",
            note="测试核定")
        self.assertTrue(verified["verified"])
        loaded = grouping.load_topology(network_version="test-topo-draft")
        self.assertTrue(loaded["verified"])
        self.assertEqual(loaded["barrier_status"], "none")


if __name__ == "__main__":
    unittest.main()