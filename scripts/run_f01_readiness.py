"""F01 就绪证据：损坏活动版本时 /api/health/ready 必须 503，修复后恢复 200。

只用临时目录、临时 SQLite 与临时发布目录；不访问外网、不读写正式实例。
输出 readiness.json（每个请求的状态码、发布健康摘要、是否泄露绝对路径）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / ".tmp/readiness.json"
TMP = Path(tempfile.mkdtemp(prefix="f01-readiness-", dir=ROOT / ".tmp"))
os.environ.update({
    "TEMP": str(TMP), "TMP": str(TMP),
    "POLICE_INSTANCE_DIR": str(TMP / "instance"),
    "POLICE_DB_PATH": str(TMP / "instance/police.db"),
    "POLICE_EVIDENCE_DIR": str(TMP / "instance/evidence"),
    "YANTAI_SITE_TRACKS": str(TMP / "instance/site_tracks.json"),
    "YANTAI_RELEASE_DIR": str(TMP / "instance/releases"),
    "POLICE_AGENT_RUNTIME_MODE": "local_multi",
    "POLICE_AGENT_LLM_ENABLED": "0",
    "POLICE_DEMO_MODE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
})
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from fastapi.testclient import TestClient  # noqa: E402
from app import case_store, db, main, warning_store, yantai_api  # noqa: E402
from app import yantai_release  # noqa: E402

case_store.init_db()
warning_store.init_db()
main._ensure_data = lambda: None
yantai_api.seed_event_store = lambda **kwargs: None
yantai_api.warm_query_caches = lambda: None


def candidate(event_id: str) -> dict:
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [
        [[120.2, 37.2], [120.21, 37.2], [120.21, 37.21], [120.2, 37.21], [120.2, 37.2]]]},
        "properties": {"id": event_id, "area_m2_utm32651": 5000.0, "area_ha": 0.5}}


def event(event_id: str) -> dict:
    return {"id": event_id, "domain": "land", "observation_status": "valid",
            "activity_status": "变化线索（待核）", "compliance_status": "许可待核",
            "disposition_status": "待研判", "priority": "P2", "area_ha": 3.0,
            "confirmed_date": "2026-11-20", "geometry": candidate(event_id)["geometry"]}


def publish(run_id: str, trigger: str) -> dict:
    return yantai_release.publish(
        run_id=run_id, trigger=trigger, source_as_of="2026-11-20",
        scenes=[], observations=[], candidates=[candidate("E1")],
        events=[event("E1")], sync_db=False)


FULL = "yt-nrt-20261214-180000-cdse"
BAD = "yt-nrt-20261214-181000-openw"
GOOD = "yt-nrt-20261214-182000-openw"
publish(FULL, "cdse")
original = yantai_release._write_txn


def crash(txn):
    if txn.get("status") == "COMMITTED" and txn.get("run_id") == BAD:
        raise SystemExit("模拟断电")
    return original(txn)


yantai_release._write_txn = crash
try:
    publish(BAD, "open-watch-manual")
except SystemExit:
    pass
finally:
    yantai_release._write_txn = original
BAD_DIR = yantai_release.RELEASE_BASE / BAD
BAD_DIR.joinpath("events_snapshot.json").write_text("{}", encoding="utf-8")
actions = yantai_release.recover_incomplete_transactions()

requests: list[dict] = []


def record(label: str, client: TestClient, url: str, expected: int) -> dict:
    response = client.get(url)
    body = response.json()
    release = body.get("release") or {}
    leaked = str(yantai_release.RELEASE_BASE) in json.dumps(body, ensure_ascii=False)
    item = {"label": label, "url": url, "expected_status": expected,
            "actual_status": response.status_code,
            "ok": response.status_code == expected,
            "body_status": body.get("status"),
            "release_ok": release.get("ok"),
            "blocked_run_ids": release.get("blocked_run_ids"),
            "blocked_slots": release.get("blocked_slots"),
            "leaked_absolute_path": leaked}
    requests.append(item)
    return item


with TestClient(main.app) as client:
    record("blocked_ready", client, "/api/health/ready", 503)
    record("blocked_health", client, "/api/health", 200)

publish(GOOD, "open-watch-manual")
with TestClient(main.app) as client:
    record("recovered_ready", client, "/api/health/ready", 200)
    record("recovered_health", client, "/api/health", 200)

health = yantai_release.release_health()
result = {
    "run_id": "fix-20261214-135336-f96cc8",
    "scenario": "活动专项包损坏 -> 就绪 503；发布同槽新版本后恢复 200",
    "recovery_actions": actions,
    "bad_run": BAD,
    "bad_dir_preserved": BAD_DIR.is_dir(),
    "bad_read_blocked": yantai_release.is_release_blocked(BAD),
    "final_release_health": health,
    "requests": requests,
    "all_requests_ok": all(item["ok"] for item in requests),
    "no_path_leak": not any(item["leaked_absolute_path"] for item in requests),
}
result["passed"] = (result["all_requests_ok"] and result["no_path_leak"]
                    and result["bad_dir_preserved"] and result["bad_read_blocked"])
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({k: result[k] for k in ("passed", "all_requests_ok",
                                         "no_path_leak", "bad_dir_preserved",
                                         "bad_read_blocked")}, ensure_ascii=False))
raise SystemExit(0 if result["passed"] else 1)
