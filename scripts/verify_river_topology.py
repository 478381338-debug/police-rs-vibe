"""人工核定河段拓扑草案，生成带签名的 verified 版本。

方案 4 第 1–2 日门禁：GIS 成员核对流向、闸口、支流汇入口、分段和候选
归属后，本脚本才把 draft 提升为 verified。未执行本脚本时，后端只出
单河段会商单，不跨段合并。

用法：
    python scripts/verify_river_topology.py \
        --topology data/yantai_river/topology/dagujiahe_osm_draft_20261209.json \
        --reviewer "张三" --note "已对照河道管理范围图核对" \
        --confirm-flow --confirm-split --confirm-assignment \
        --barriers none --tributaries none
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(payload: dict, reviewer: str, note: str,
           barriers: str, tributaries: str,
           source_sha256: str) -> dict:
    if not reviewer.strip():
        raise SystemExit("--reviewer 不能为空：核定必须留签字人")
    out = json.loads(json.dumps(payload, ensure_ascii=False))
    verification = out.setdefault("verification", {})
    verification.update({
        "status": "verified",
        "verified_by": reviewer.strip(),
        "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_sha256": source_sha256,
        "checklist": {
            "flow_direction": "checked",
            "barriers_and_gates": f"checked:{barriers}",
            "tributaries": f"checked:{tributaries}",
            "reach_split": "checked",
            "candidate_assignment": "checked",
        },
        "note": note.strip() or "已按方案4核对流向、闸口、支流、分段与候选归属。",
    })
    out.setdefault("flow", {})["verified"] = True
    out["barrier_status"] = barriers
    out["tributary_status"] = tributaries
    out["verified_at"] = verification["verified_at"]
    out["verified_by"] = verification["verified_by"]
    for reach in out.get("reaches") or []:
        reach["network_version"] = out.get("network_version")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="核定河段拓扑草案")
    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--note", default="")
    parser.add_argument("--barriers", choices=("none", "present", "unknown"),
                        default="unknown")
    parser.add_argument("--tributaries", choices=("none", "present", "unknown"),
                        default="unknown")
    parser.add_argument("--confirm-flow", action="store_true")
    parser.add_argument("--confirm-split", action="store_true")
    parser.add_argument("--confirm-assignment", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    missing = [flag for flag, ok in (
        ("--confirm-flow", args.confirm_flow),
        ("--confirm-split", args.confirm_split),
        ("--confirm-assignment", args.confirm_assignment),
    ) if not ok]
    if missing:
        raise SystemExit("缺少人工确认项：" + "、".join(missing))
    payload = json.loads(args.topology.read_text(encoding="utf-8"))
    verified = verify(payload, args.reviewer, args.note,
                      args.barriers, args.tributaries, _sha256(args.topology))
    out = args.out or args.topology.with_name(
        args.topology.stem + "_verified.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(verified, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"{out} verified_by={verified['verified_by']} "
          f"reaches={len(verified.get('reaches') or [])}")


if __name__ == "__main__":
    main()