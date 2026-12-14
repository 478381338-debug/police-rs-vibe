"""Read-only audit. Standard library only. Never calls cloud services."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath

BASE = Path(__file__).resolve().parents[3] / "outputs/比赛方案/优化验收"

def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))

def lines(p):
    return [json.loads(x) for x in p.read_text(encoding="utf-8-sig").splitlines() if x.strip()]

def sha(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()

def audit(root):
    index = "R12/evidence_index.json"
    data = read(root / index)
    progress = read(root / "progress.json")
    errors = []
    if data.get("run_id") != progress.get("run_id") or root.name != progress.get("run_id"):
        errors.append("run_id mismatch")
    seen = set()
    for rec in data["files"]:
        name = rec["path"].replace("\\", "/")
        path = (root / name).resolve()
        if name == index:
            errors.append("self-indexed: " + name)
            continue
        if (not path.is_relative_to(root) or PurePosixPath(name).is_absolute()
                or ":" in name or ".." in PurePosixPath(name).parts):
            errors.append("invalid relative path")
            continue
        if name.casefold() in seen:
            errors.append("duplicate: " + name)
        seen.add(name.casefold())
        if not path.is_file() or path.stat().st_size != rec["bytes"] or sha(path) != rec["sha256"]:
            errors.append("missing or changed: " + name)
    actual = {p.relative_to(root).as_posix().casefold() for p in root.rglob("*")
              if p.is_file() and p != root / index}
    for name in sorted(actual - seen):
        errors.append("not indexed: " + name)
    if data.get("file_count") != len(data["files"]) or data.get("total_bytes") != sum(x["bytes"] for x in data["files"]):
        errors.append("index totals mismatch")
    pending = []
    incomplete = {}
    for task in progress["tasks"]:
        status = task.get("status")
        if status not in ("passed", "not_applicable"):
            pending.append(task["id"])
        missing = [s for s in task.get("required", []) if s != index and s.casefold() not in seen]
        if missing:
            incomplete[task["id"]] = missing
            if status == "passed":
                errors.append("passed without files: " + task["id"])
        if status in ("blocked", "not_applicable") and not (task.get("reason") or task.get("blocked_by")):
            errors.append("missing reason: " + task["id"])
    return {"scope":"file_integrity_only", "entries":len(seen), "errors":errors,
            "pending":pending, "unavailable_deliverables":incomplete}

def history():
    old = BASE / "review-20261213-205046-4bfdbc"
    inc = BASE / "inc-20261213"
    corrupt = read(BASE / "执行复核-20261214-新版/corrupt.json")
    e = read(inc / "E/cloud_stage_e_eval.json")["rows"]
    rv = lines(old / "R06/candidate/paired_results.jsonl")
    pilot = read(inc / "D/human_walkthrough_summary.json")
    return {
        "scope":"archived_files_only",
        "recovery_actions":[x["action"] for x in corrupt["recovery"]],
        "stored_statuses":corrupt["statuses"],
        "stage_e_rows":len(e),
        "runtime_ok_200":sum(x["ok"] and x.get("status_code")==200 and x.get("execution_env")=="agentarts_runtime" for x in e),
        "impact_tool_counts":[x["tool_count"] for x in e if x["id"]=="E-PROBE-B-IMPACT"],
        "local_rows":len(rv), "local_arg_checks_present":sum(x.get("arg_checks") is not None for x in rv),
        "heldout":read(old / "R06/candidate/metrics.json")["heldout_rewrites"]["count"],
        "browser_passed":sum(x["pass"] is True for x in lines(old / "R04/browser.log")),
        "walkthrough":{k:pilot[k] for k in ("participant_count","case_count","receipt_count")},
        "archived_index":audit(old.resolve())
    }

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", type=Path)
    opts = ap.parse_args()
    if opts.run_dir:
        folder = opts.run_dir.resolve()
        if folder.parent != BASE.resolve():
            ap.error("请选择优化验收目录下的单次运行目录")
        result = audit(folder)
    else:
        result = history()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(1 if result.get("errors") else 0)
