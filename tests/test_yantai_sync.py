"""同步账本与 HTTP 契约测试：投影白名单、鉴权隔离、流水、收件、基线、清理预览。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app import case_store, db, sync_service, yantai_release, yantai_sync


def _candidate(event_id: str = "SYNC-1") -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [[
            [120.20, 37.20], [120.21, 37.20], [120.21, 37.21],
            [120.20, 37.21], [120.20, 37.20]]]},
        "properties": {
            "id": event_id, "area_m2_utm32651": 5000.0, "priority": "P3",
            "evidence_tier": "C", "valid_ratio": 0.9,
            "first_alarm_date": "2026-12-01", "geom_sha256": "a" * 64,
            "internal_note": "不得外发",
        },
    }


def _event(event_id: str = "SYNC-1") -> dict:
    return {
        "id": event_id, "domain": "mining",
        "observation_status": "valid", "activity_status": "变化线索（待核）",
        "compliance_status": "暂不评估（资料未取得）",
        "disposition_status": "待复核", "priority": "P3", "area_ha": 0.5,
        "centroid_lonlat": [120.205, 37.205],
        "geometry": _candidate(event_id)["geometry"],
        "first_alarm_date": "2026-12-01", "geom_sha256": "a" * 64,
        "valid_ratio": 0.9, "secret_note": "不得外发",
    }


class SyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="yantai-sync-"))
        cls.instance = cls.tmp / "instance"
        cls.instance.mkdir(parents=True, exist_ok=True)
        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.instance
        case_store.EVIDENCE_DIR = cls.instance / "evidence"
        case_store.init_db()
        yantai_release.RELEASE_BASE = cls.tmp / "yantai_releases"
        yantai_release.LATEST_PATH = yantai_release.RELEASE_BASE / "LATEST.json"
        yantai_release.PRUNE_AUDIT_PATH = yantai_release.RELEASE_BASE / "prune_audit.jsonl"
        yantai_release.AUDIT_PATH = cls.instance / "yantai_release_audit.jsonl"
        cls._old = (yantai_sync.SYNC_BASE, yantai_sync.SPOOL_BASE,
                    yantai_sync.BASELINE_BASE, yantai_sync.DB_PATH,
                    yantai_sync.ENABLED, yantai_sync.DEFAULT_CHANNEL)
        yantai_sync.SYNC_BASE = cls.tmp / "yantai_sync"
        yantai_sync.SPOOL_BASE = yantai_sync.SYNC_BASE / "spool"
        yantai_sync.BASELINE_BASE = yantai_sync.SYNC_BASE / "baselines"
        yantai_sync.DB_PATH = cls.instance / "yantai_sync.db"
        yantai_sync.ENABLED = True
        yantai_sync.DEFAULT_CHANNEL = "yantai-core"
        yantai_sync.init_db()
        cls.channel = "yantai-core"
        yantai_sync.ensure_channel(cls.channel, "aoi")
        cls.device = yantai_sync.issue_credential("yt-win-01", [cls.channel])
        cls.token = cls.device["token"]
        cls.client = TestClient(sync_service.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        (yantai_sync.SYNC_BASE, yantai_sync.SPOOL_BASE,
         yantai_sync.BASELINE_BASE, yantai_sync.DB_PATH,
         yantai_sync.ENABLED, yantai_sync.DEFAULT_CHANNEL) = cls._old
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(yantai_release.RELEASE_BASE, ignore_errors=True)
        shutil.rmtree(yantai_sync.SYNC_BASE, ignore_errors=True)
        yantai_sync.DB_PATH.unlink(missing_ok=True)
        yantai_sync.init_db()
        yantai_sync.ensure_channel(self.channel, "aoi")
        self.token = yantai_sync.issue_credential(
            "yt-win-01", [self.channel])["token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def _publish(self, run_id: str, events: list[dict] | None = None) -> dict:
        return yantai_release.publish(
            run_id=run_id, trigger="test", source_as_of="2026-12-01",
            scenes=[{"id": "S2A_TEST"}], observations=[
                {"date": "2026-12-01", "status": "valid", "valid_ratio": 0.9}],
            candidates=[_candidate()], events=events if events is not None
            else [_event()], sync_db=False)

    def _url(self, suffix: str) -> str:
        return f"/api/sync/v1/channels/{self.channel}/{suffix}"

    # ---------------------------------------------------------- 投影与发布
    def test_publish_projection_whitelist_and_geometry(self):
        result = self._publish("yt-nrt-20261209-000001-openw")
        self.assertTrue(result["ok"])
        self.assertEqual(result["delivery"]["seq"], 1)
        latest = yantai_sync.latest(self.channel)
        self.assertEqual(latest["run_id"], "yt-nrt-20261209-000001-openw")
        doc = yantai_sync.manifest(self.channel, result["run_id"],
                                   latest["manifest_sha256"])
        self.assertNotIn("secret_note", json.dumps(doc, ensure_ascii=False))
        core = [a for a in doc["assets"] if a["asset_class"] == "core"]
        self.assertEqual({a["logical_path"] for a in core},
                         {"events_snapshot.json", "observations_delta.json",
                          "candidates.geojson"})
        self.assertTrue(all("real_path" not in a for a in doc["assets"]))
        raw = (yantai_sync.SPOOL_BASE / self.channel / result["run_id"] /
               latest["manifest_sha256"])
        events = json.loads((raw / "events_snapshot.json").read_text("utf-8"))
        item = events["items"][0]
        self.assertNotIn("geometry", item)
        self.assertIn("grid_cell", item)
        self.assertNotIn("secret_note", item)
        candidates = json.loads((raw / "candidates.geojson").read_text("utf-8"))
        feature = candidates["features"][0]
        self.assertEqual(feature["geometry"]["type"], "Polygon")
        self.assertEqual(feature["geometry"]["coordinates"][0][0], [120.20, 37.20])
        self.assertNotIn("internal_note", feature["properties"])

    def test_publish_projection_is_deterministic(self):
        result = self._publish("yt-nrt-20261209-000010-openw")
        first = yantai_sync._build_release_package(
            self.channel, result["run_id"])["manifest_sha256"]
        second = yantai_sync._build_release_package(
            self.channel, result["run_id"])["manifest_sha256"]
        self.assertEqual(first, second)

    # -------------------------------------------------------------- 鉴权
    def test_auth_isolation(self):
        self._publish("yt-nrt-20261209-000002-openw")
        self.assertEqual(self.client.get(self._url("latest")).status_code, 401)
        bad = {"Authorization": "Bearer cred_nope.secret"}
        self.assertEqual(self.client.get(self._url("latest"),
                                         headers=bad).status_code, 401)
        limited = yantai_sync.issue_credential(
            "yt-reader", [self.channel], ["read_core"])
        response = self.client.post(
            self._url("objects/" + "0" * 64 + "/download-ticket"),
            headers={"Authorization": f"Bearer {limited['token']}"})
        self.assertEqual(response.status_code, 403)
        other = yantai_sync.issue_credential("yt-other", ["yantai-precise"])
        response = self.client.get(
            f"/api/sync/v1/channels/{self.channel}/latest",
            headers={"Authorization": f"Bearer {other['token']}"})
        self.assertEqual(response.status_code, 404)

    # -------------------------------------------------------- 流水与基线
    def test_changes_pagination_and_receipt_idempotency(self):
        self._publish("yt-nrt-20261209-000003-openw")
        self._publish("yt-nrt-20261209-000004-openw")
        body = self.client.get(self._url("changes"), params={
            "epoch": yantai_sync.latest(self.channel)["stream_epoch"],
            "after": 0, "limit": 1}, headers=self.headers).json()
        self.assertEqual(body["through_seq"], 2)
        self.assertEqual(len(body["items"]), 1)
        self.assertTrue(body["has_more"])
        second = self.client.get(self._url("changes"), params={
            "epoch": body["stream_epoch"], "after": body["next_after"],
            "limit": 1, "through": body["through_seq"]},
            headers=self.headers).json()
        self.assertEqual(second["items"][0]["seq"], 2)
        self.assertFalse(second["has_more"])
        item = second["items"][0]
        payload = {"stream_epoch": second["stream_epoch"],
                   "run_id": item["run_id"],
                   "manifest_sha256": item["manifest_sha256"],
                   "committed_at": "2026-12-09T00:00:00+08:00",
                   "asset_class": "core"}
        first = self.client.put(self._url(f"receipts/{item['seq']}"),
                                json=payload, headers=self.headers)
        again = self.client.put(self._url(f"receipts/{item['seq']}"),
                                json=payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(again.json()["duplicate"])
        bad = dict(payload, manifest_sha256="f" * 64)
        self.assertEqual(self.client.put(self._url(f"receipts/{item['seq']}"),
                                         json=bad,
                                         headers=self.headers).status_code, 409)

    def test_cursor_expired_after_window(self):
        self._publish("yt-nrt-20261209-000005-openw")
        with mock.patch.object(yantai_sync, "WINDOW_DAYS", 1):
            import sqlite3

            conn = sqlite3.connect(str(yantai_sync.DB_PATH))
            conn.execute("UPDATE actions SET committed_at="
                         "'2020-01-01T00:00:00+00:00'")
            conn.commit()
            conn.close()
            epoch = yantai_sync.latest(self.channel)["stream_epoch"]
            response = self.client.get(self._url("changes"), params={
                "epoch": epoch, "after": 0}, headers=self.headers)
            self.assertEqual(response.status_code, 410)
            self.assertEqual(response.json()["error"], "cursor_expired")
            baseline = self.client.get(self._url("baselines/latest"),
                                       headers=self.headers).json()
            self.assertEqual(baseline["at_seq"], 1)
            receipt = self.client.put(
                self._url(f"baselines/{baseline['baseline_id']}/receipt"),
                json={"digest": baseline["digest"], "at_seq": 1},
                headers=self.headers)
            self.assertEqual(receipt.status_code, 200)

    # -------------------------------------------------------- 下载与回滚
    def test_download_range_and_ticket(self):
        result = self._publish("yt-nrt-20261209-000006-openw")
        latest = yantai_sync.latest(self.channel)
        doc = yantai_sync.manifest(self.channel, result["run_id"],
                                   latest["manifest_sha256"])
        asset = [a for a in doc["assets"]
                 if a["logical_path"] == "events_snapshot.json"][0]
        response = self.client.get(
            self._url(f"objects/{asset['sha256']}/download"), headers={
                **self.headers, "Range": "bytes=0-9"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, (yantai_sync.SPOOL_BASE / self.channel /
                         result["run_id"] / latest["manifest_sha256"] /
                         "events_snapshot.json").read_bytes()[:10])
        ticket = self.client.post(
            self._url(f"objects/{asset['sha256']}/download-ticket"),
            headers=self.headers).json()
        self.assertIn("ticket=", ticket["path"])
        anon = self.client.get(ticket["path"])
        self.assertEqual(anon.status_code, 200)
        self.assertEqual(anon.headers.get("x-content-sha256"), asset["sha256"])

    def test_rollback_records_new_seq(self):
        self._publish("yt-nrt-20261209-000007-openw")
        second = self._publish("yt-nrt-20261209-000008-openw")
        self.assertEqual(second["delivery"]["seq"], 2)
        yantai_release.rollback("yt-nrt-20261209-000007-openw")
        latest = yantai_sync.latest(self.channel)
        self.assertEqual(latest["seq"], 3)
        self.assertEqual(latest["run_id"], "yt-nrt-20261209-000007-openw")
        self.assertEqual(latest["action"], "rollback")

    # ---------------------------------------------------------- 清理保护
    def test_retention_preview_and_protection(self):
        self._publish("yt-nrt-20261209-000009-openw")
        protected = yantai_sync.protected_run_ids()
        self.assertIn("yt-nrt-20261209-000009-openw", protected)
        with mock.patch.dict("os.environ", {"YANTAI_RETENTION_MODE": "preview"}):
            result = yantai_release.prune_releases(keep=1)
        self.assertTrue(result["preview"])
        self.assertTrue((yantai_release.RELEASE_BASE /
                         "yt-nrt-20261209-000009-openw").is_dir())
        report = yantai_sync.retention_report()
        self.assertIn("yt-nrt-20261209-000009-openw", report["protected_runs"])


if __name__ == "__main__":
    unittest.main()