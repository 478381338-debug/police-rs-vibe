"""A3.5/B2：隔离版本的接口级访问控制（2026-12-14）。

- 活动版本被隔离：`/api/yantai/releases/{run_id}` 返回 503；
- `/api/health/ready` 返回 503，且响应不含绝对路径；
- 未登录访问更正资料列表被拒绝（401/403），不返回任何条目。
只使用临时发布目录、临时 SQLite 与临时注册表。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from app import yantai_release


def _candidate(event_id: str) -> dict:
    return {"type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[
                [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
                [120.20, 37.21], [120.20, 37.20]]]},
            "properties": {"id": event_id, "area_m2_utm32651": 5000.0,
                           "area_ha": 0.5}}


def _event(event_id: str) -> dict:
    return {"id": event_id, "domain": "land", "observation_status": "valid",
            "activity_status": "变化线索（待核）", "compliance_status": "许可待核",
            "disposition_status": "待研判", "priority": "P2", "area_ha": 3.0,
            "confirmed_date": "2026-11-20",
            "geometry": _candidate(event_id)["geometry"]}


class BlockedReleaseAccessTest(unittest.TestCase):
    RUN = "yt-nrt-20261214-120000-openw"

    def setUp(self):
        from app import case_store, db, warning_store

        self.tmp = Path(tempfile.mkdtemp(prefix="blocked-api-"))
        self._saved = (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
                       yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH,
                       db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR,
                       os.environ.get("YANTAI_SITE_TRACKS"))
        yantai_release.RELEASE_BASE = self.tmp / "releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = self.tmp / "prune.jsonl"
        yantai_release.AUDIT_PATH = self.tmp / "audit.jsonl"
        yantai_release.RELEASE_BASE.mkdir(parents=True, exist_ok=True)
        db.DB_PATH = self.tmp / "police.db"
        case_store.INSTANCE = self.tmp
        case_store.EVIDENCE_DIR = self.tmp / "evidence"
        os.environ["YANTAI_SITE_TRACKS"] = str(self.tmp / "registry.json")
        case_store.init_db()
        warning_store.init_db()
        self._publish()

    def tearDown(self):
        from app import case_store, db

        (yantai_release.RELEASE_BASE, yantai_release.LATEST_PATH,
         yantai_release.PRUNE_AUDIT_PATH, yantai_release.AUDIT_PATH,
         db.DB_PATH, case_store.INSTANCE, case_store.EVIDENCE_DIR,
         saved_tracks) = self._saved
        if saved_tracks is None:
            os.environ.pop("YANTAI_SITE_TRACKS", None)
        else:
            os.environ["YANTAI_SITE_TRACKS"] = saved_tracks
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _publish(self) -> None:
        result = yantai_release.publish(
            run_id=self.RUN, trigger="open-watch-manual",
            source_as_of="2026-11-20", scenes=[], observations=[],
            candidates=[_candidate("E1")], events=[_event("E1")], sync_db=False)
        assert result["ok"], result

    def _block(self) -> None:
        (yantai_release.RELEASE_BASE / self.RUN /
         "events_snapshot.json").write_text("{}", encoding="utf-8")
        yantai_release.audit_active_releases()
        assert yantai_release.is_release_blocked(self.RUN)

    def test_release_detail_returns_503_when_blocked(self):
        from fastapi.testclient import TestClient

        from app import main

        self._block()
        with TestClient(main.app) as client:
            response = client.get(f"/api/yantai/releases/{self.RUN}")
        assert response.status_code == 503, response.text
        body = response.text
        assert str(self.tmp) not in body
        assert "事件" not in body or "已隔离" in body

    def test_health_ready_503_and_no_path_leak(self):
        from fastapi.testclient import TestClient

        from app import main

        self._block()
        with TestClient(main.app) as client:
            ready = client.get("/api/health/ready")
            body = ready.json()
            unauthenticated = client.get("/api/yantai/material-revisions")
        assert ready.status_code == 503, ready.text
        assert body["release"]["ok"] is False
        assert self.RUN in json.dumps(body["release"], ensure_ascii=False)
        assert str(self.tmp) not in ready.text
        # 未登录读取更正资料必须被拒，且不返回条目。
        assert unauthenticated.status_code in (401, 403), unauthenticated.text
        assert "items" not in unauthenticated.text


if __name__ == "__main__":
    unittest.main()
