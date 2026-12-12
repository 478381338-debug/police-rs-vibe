import unittest

from app import agent_tools


class NewToolsTest(unittest.TestCase):
    def test_negative_cases_seed_is_searchable(self):
        result = agent_tools.call_tool(
            "search_negative_cases",
            {"query": "农田清表", "top_k": 3},
            {"id": 1, "role": "admin"},
        )
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["data"]["count"], 1)
        self.assertIn("NEG-YT-001", [item["id"] for item in result["data"]["items"]])
        self.assertEqual(result["data"]["review_status"], "draft_for_review")

    def test_classify_event_001_is_excluded_not_sentenced(self):
        result = agent_tools.call_tool(
            "classify_disturbance", {"event_id": "YT-E-2026-001"}, {"id": 1, "role": "admin"}
        )
        self.assertTrue(result["ok"])
        # R2：农田静态标签只触发复核，不能单独排除；必须有同地同窗决定性材料。
        self.assertEqual(result["data"]["decision"], "need_more")
        self.assertFalse(result["data"]["decision_basis"]["decisive_counter"])
        self.assertTrue(result["data"]["no_probability"])
        labels = [item["label"] for item in result["data"]["hypotheses"]]
        self.assertIn("农田清表 / 秋收翻耕", labels)

    def test_classify_event_003_needs_more(self):
        result = agent_tools.call_tool(
            "classify_disturbance", {"event_id": "YT-E-2026-003"}, {"id": 1, "role": "admin"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["decision"], "need_more")

    def test_evidence_sufficiency_penalizes_observation_gap(self):
        high = agent_tools.call_tool(
            "score_evidence_sufficiency", {"event_id": "YT-E-2026-001"}, {"id": 1, "role": "admin"}
        )
        gap = agent_tools.call_tool(
            "score_evidence_sufficiency", {"event_id": "YT-E-2026-003"}, {"id": 1, "role": "admin"}
        )
        self.assertTrue(high["ok"] and gap["ok"])
        self.assertEqual(high["data"]["band"], "high")
        self.assertEqual(gap["data"]["band"], "low")
        self.assertFalse(gap["data"]["checks"]["not_observation_gap"])

    def test_management_zones_explicitly_unavailable(self):
        result = agent_tools.call_tool(
            "match_management_zones", {"lon": 120.222, "lat": 37.132}, {"id": 1, "role": "admin"}
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["data"]["available"])
        self.assertIn("尚未接入", result["data"]["reason"])


if __name__ == "__main__":
    unittest.main()