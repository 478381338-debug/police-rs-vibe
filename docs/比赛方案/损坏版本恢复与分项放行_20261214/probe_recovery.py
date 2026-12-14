"""在项目根运行。只测试临时包，使用模拟中断和 sync_db=False。"""
import os,sys,json,runpy,tempfile
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[3]
if Path.cwd().resolve() != root or not (root / "tests/test_release_slots.py").is_file():
    raise SystemExit("请从本方案所在的项目根运行")
if not __debug__:
    raise SystemExit("请勿关闭断言")
sys.path.insert(0, str(root))
base = root / ".tmp"
base.mkdir(exist_ok=True)
if not base.resolve().is_relative_to(root):
    raise SystemExit("临时目录不在项目内")

def probe(ns, damaged):
    yr = ns["yantai_release"]
    t = ns["PublishTransactionTest"]()
    t.setUp()
    assert t.tmp.resolve().is_relative_to(Path(tempfile.tempdir))
    assert yr.RELEASE_BASE.resolve().is_relative_to(t.tmp.resolve())
    class Stop(BaseException):
        pass
    try:
        full = "yt-nrt-20261207-120000-cdse"
        rid = "yt-nrt-20261209-180000-openw"
        assert t._publish(full, "cdse", [ns["_event"]("F1")])["ok"]
        write = yr._write_txn
        def stop(tx):
            if tx["status"] == "COMMITTED" and tx["run_id"] == rid:
                raise Stop()
            write(tx)
        with patch.object(yr, "_write_txn", stop):
            try:
                t._publish_with_registry(rid)
            except Stop:
                pass
            else:
                raise AssertionError("未命中日志提交前中断点")
        folder = yr.RELEASE_BASE / rid
        assert yr.latest()["slots"][yr.SLOT_MINING_BELT]["active_run_id"] == rid
        assert yr.verify_checksums(folder)[0]
        if damaged:
            (folder / "events_snapshot.json").write_text("{}", encoding="utf-8")
            assert not yr.verify_checksums(folder)[0]
        pointer = yr.LATEST_PATH.read_bytes()
        reg = t.tmp / "registry.json"
        before = reg.read_bytes()
        rounds = []
        for _ in range(2):
            actions = yr.recover_incomplete_transactions()
            statuses = [x["status"] for x in yr._pending_txns() if x["run_id"] == rid]
            rounds.append(dict(actions=actions, statuses=statuses,
                preserved=folder.is_dir() and reg.exists() and reg.read_bytes()==before
                and yr.LATEST_PATH.read_bytes()==pointer,
                integrity=folder.is_dir() and yr.verify_checksums(folder)[0]))
        expected = "RECOVERY_BLOCKED" if damaged else "COMMITTED"
        action = "blocked" if damaged else "mark_committed"
        ok = all(r["preserved"] and r["statuses"] == [expected] and
                 r["integrity"] == (not damaged) for r in rounds)
        relevant = [[a["action"] for a in r["actions"] if a["run_id"] == rid] for r in rounds]
        ok = ok and relevant[0] == [action] and relevant[1] in ([["blocked"], []] if damaged else [[]])
        return dict(damaged=damaged, expected=expected, rounds=rounds, passed=ok)
    finally:
        t.tearDown()

with tempfile.TemporaryDirectory(dir=base, prefix="slot-review-") as tmp:
    tempfile.tempdir = tmp
    os.environ.update(TEMP=tmp, TMP=tmp, POLICE_INSTANCE_DIR=tmp,
        POLICE_DB_PATH=str(Path(tmp)/"test.db"), POLICE_EVIDENCE_DIR=str(Path(tmp)/"evidence"),
        YANTAI_SITE_TRACKS=str(Path(tmp)/"tracks.json"))
    ns = runpy.run_path("tests/test_release_slots.py")
    results = [probe(ns, d) for d in (False, True)]
    print(json.dumps(results, indent=2, ensure_ascii=False))
    sys.exit(0 if all(r["passed"] for r in results) else 1)
