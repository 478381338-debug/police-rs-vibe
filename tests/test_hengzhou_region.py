"""横州-烟台双样区口径测试：默认烟台、按 region 显式切换、事件号前缀隔离。"""
from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app import agent_api, agent_tools, case_store, db, main, warning_store, yantai_api


class HengzhouRegionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="hengzhou-"))
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.init_db()
        warning_store.sync_events(yantai_api._base_events())
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_default_is_yantai_only(self):
        payload = self.client.get("/api/yantai/events").json()
        self.assertEqual(payload["region"], "yantai")
        ids = {item["id"] for item in payload["items"]}
        self.assertEqual(ids, {"YT-E-2026-001", "YT-E-2026-002", "YT-E-2026-003"})

    def test_explicit_region_switch(self):
        hz = self.client.get("/api/yantai/events", params={"region": "hengzhou"}).json()
        self.assertEqual({item["id"] for item in hz["items"]}, {"HZ-E-2026-001", "HZ-E-2026-002"})
        both = self.client.get("/api/yantai/events", params={"region": "all"}).json()
        self.assertEqual(len(both["items"]), 5)
        bad = self.client.get("/api/yantai/events", params={"region": "beijing"})
        self.assertEqual(bad.status_code, 400)

    def test_hengzhou_event_detail(self):
        event = self.client.get("/api/yantai/events/HZ-E-2026-001").json()
        self.assertEqual(event["domain"], "river")
        self.assertEqual(event["observation_status"], "valid")
        self.assertEqual(event["disposition_status"], "待核查")
        self.assertIn("缺资料", event["compliance_status"])
        self.assertTrue(event["geometry"]["coordinates"])
        negative = self.client.get("/api/yantai/events/HZ-E-2026-002").json()
        self.assertEqual(negative["domain"], "agriculture")
        self.assertEqual(negative["lifecycle"], "待排除")

    def test_tools_region_and_cross_lookup(self):
        hz = agent_tools.list_yantai_events(region="hengzhou")
        self.assertEqual(hz["count"], 2)
        self.assertEqual(hz["region"], "hengzhou")
        default = agent_tools.list_yantai_events()
        self.assertTrue(all(item["id"].startswith("YT-") for item in default["items"]))
        detail = agent_tools.get_yantai_event("HZ-E-2026-001")
        self.assertEqual(detail["id"], "HZ-E-2026-001")
        with self.assertRaises(agent_tools.ToolError):
            agent_tools.list_yantai_events(region="none")

    def test_openapi_23_tools_descriptions_and_hz_pattern(self):
        spec = self.client.get("/api/agent/openapi.json").json()
        self.assertTrue(spec["info"].get("description"))
        paths = spec["paths"]
        self.assertEqual(len(paths), 23)
        checked_patterns = 0
        for path, item in paths.items():
            post = item["post"]
            self.assertTrue(post.get("description"), path)
            req_schema = post["requestBody"]["content"]["application/json"]["schema"]
            self.assertTrue(req_schema.get("description"), path)
            resp_schema = post["responses"]["200"]["content"]["application/json"]["schema"]
            self.assertTrue(resp_schema.get("description"), path)
            for prop_name, prop in (req_schema.get("properties") or {}).items():
                self.assertTrue(prop.get("description"), f"{path}.{prop_name}")
                if prop_name == "event_id" and "pattern" in prop:
                    pat = re.compile(prop["pattern"])
                    self.assertRegex("YT-E-2026-001", pat)
                    self.assertRegex("HZ-E-2026-001", pat)
                    checked_patterns += 1
        self.assertEqual(checked_patterns, 5)

    def test_hengzhou_native_agent_and_negative_kb(self):
        kb = agent_tools.search_negative_cases("河道 洲滩 采砂", region="hengzhou")
        self.assertGreaterEqual(kb["count"], 1)
        self.assertEqual(kb["items"][0]["id"], "NEG-HZ-001")

        diag = agent_tools.classify_disturbance("HZ-E-2026-001")
        self.assertEqual(diag["decision"], "need_more")
        kb_refs = [h.get("kb_ref") for h in diag["hypotheses"] if h.get("kb_ref")]
        self.assertIn("NEG-HZ-001", kb_refs)

        user = {"id": 0, "username": "agent_service", "role": "reviewer", "active": True}
        overview_res = agent_api.run_agent("横州郁江采砂情况怎么样？", user)
        self.assertIn("HZ-E-2026-001", overview_res["answer"])
        legal_res = agent_api.run_agent("HZ-E-2026-001 涉及哪些法条？", user)
        self.assertIn("第三百四十三条", legal_res["answer"])


if __name__ == "__main__":
    unittest.main()