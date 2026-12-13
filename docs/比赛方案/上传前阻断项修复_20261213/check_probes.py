"""只读检查 20261213 三份隔离探针的固定样例，不能单独用于放行。"""
import argparse
import json
from pathlib import Path


def read_doc(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 顶层应为对象")
    return data


def assess(f, p, c):
    rows = []

    def check(name, actual, expected):
        # False 与 0 等值，但含义不同。
        ok = type(actual) is type(expected) and actual == expected
        rows.append(dict(name=name, ok=ok, actual=actual, expected=expected))

    for days, first in [("[0, 5, 10, 15]", 15), ("[0, 5, 10, 15, 20]", 15),
                        ("[0, 10, 95]", 95), ("[0, 15]", 15), ("[0, 91]", None)]:
        check("B3.confirmed " + days, f[days]["confirmed"], first is not None)
        check("B3.first_day " + days, f[days]["first_day"], first)
    for case, state in [("one_miss", "recovery_pending"), ("two_miss", "inactive"),
                        ("growing", "active")]:
        check("T3." + case, [r["temporal"]["state"] for r in f[case]], [state])
    check("B3.growing", f["growing"][0]["confirmed_date"], "2025-07-25")
    for case in ("one_miss", "two_miss"):
        check("T3.last_active." + case, f[case][0]["temporal"]["last_active_date"],
              "2025-06-20")
    for key in ("gap", "gap_no_corridor", "valid"):
        check("R2." + key, f["gate"][key], "retain" if key == "valid" else "gap_stop")
    check("T4.dry_run", f["dry_run_created_registry"], False)
    for side in ("input", "event", "candidate"):
        check("T4." + side, f["temporal_" + side]["state"], "inactive")
    for source, refs in (("fixture", f["mismatched_refs"]), ("publish", p["ref_probe"])):
        check("R3.accepted." + source, refs["accepted"], 0)
        check("R3.refs." + source, sorted(refs["refs"]), ["event:E1", "run:old"])
    check("R3.invalid", p["ref_probe"]["invalid_refs"], 2)
    check("R3.overwrite", p["ref_probe"]["question_overwritten"], False)
    check("T4.intercepted", p["publish_call_intercepted"], True)
    check("T4.before_absent", p["registry_before"], None)
    check("T4.after_absent", p["registry_after"], None)
    check("T4.unchanged", p["failure_kept_registry_unchanged"], True)
    # 原探针只在注册表存在时写入轨迹数。
    check("T4.new_tracks", p.get("tracks_after_failed_publish", 0), 0)
    for pool in ("small_patch_pool", "small_patch_pool_by_score"):
        check("B5." + pool, p["pool_probe"][pool], ["X"])
    if not isinstance(p["extra_files"], list):
        raise ValueError("extra_files 应为文件名数组")
    for filename in ("small_candidates.geojson", "track_history.json", "provenance_manifest.json"):
        check("attachments." + filename, p["extra_files"].count(filename), 1)
    for run in ("yt-nrt-20261207-125935-layers-7642", "yt-nrt-20261210-022000-openw"):
        package = p["old_packages"][run]
        check("old.gate." + run, package["gate"]["ok"], True)
        check("old.checksum." + run, package["checksum_ok"], True)
    check("MCP.probe_tools", p["tools"], 30)
    check("MCP.missing_roles", p["missing_roles"], [])
    for key, value in (("ok", True), ("tool_count", 30), ("role_covered", 30), ("errors", [])):
        check("MCP." + key, c[key], value)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixture", "publish", "consistency"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    try:
        rows = assess(*(read_doc(path) for path in
                        (args.fixture, args.publish, args.consistency)))
    except (OSError, KeyError, IndexError, ValueError, TypeError) as exc:
        print(json.dumps({"status": "INVALID_INPUT", "error": str(exc)}, ensure_ascii=False))
        return 2
    errors = [row for row in rows if not row["ok"]]
    print(json.dumps(dict(scope="fixed_probes_only", total=len(rows), failed=len(errors),
                          failures=errors), ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
