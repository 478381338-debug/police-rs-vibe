"""独立 CLI：矿带 25 景 rebuilt 切片逐像元精确等价性核验与原件回传闭环工具。

用法：
  # 1) 无原件回传时：生成结构/SCL/跨源 MPC 核验报告（GAP-MB-EXACT-001 保持 waiting_external）
  .venv\\Scripts\\python.exe scripts/verify_rebuilt_equivalence.py --run-id rsfree-20261216-1535

  # 2) 原件字节目录回传后：执行逐字节 + 全波段逐像元核对，通过才写入回执并可关闭 GAP-MB-EXACT-001
  .venv\\Scripts\\python.exe scripts/verify_rebuilt_equivalence.py --run-id rsfree-20261216-1535 --original-dir <原件目录>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rs_free.orchestrator import advance, write_gaps  # noqa: E402
from rs_free.rebuilt_audit import audit_rebuilt_chips  # noqa: E402
from rs_free.util import append_jsonl, now_iso, write_json  # noqa: E402
from scripts.rs_free_run import Run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", default="rsfree-20261216-1535")
    ap.add_argument("--original-dir", default="")
    ap.add_argument("--skip-mpc", action="store_true")
    args = ap.parse_args()

    run = Run(args.run_id)
    orig_dir = Path(args.original_dir) if args.original_dir else None
    rep = audit_rebuilt_chips(
        run.root,
        run.run_dir,
        adapter=None if args.skip_mpc else run.adapter,
        original_dir=orig_dir,
        cross_check_mpc=not args.skip_mpc,
    )

    gaps_p = run.run_dir / "gaps.json"
    if gaps_p.is_file():
        gaps_doc = json.loads(gaps_p.read_text(encoding="utf-8"))
        for g in gaps_doc.get("gaps") or []:
            if g.get("gap_id") == "GAP-MB-EXACT-001":
                verified_total = rep["exact_count"] + rep["pixel_exact_verified_count"]
                g["local_items_found"] = verified_total
                g.setdefault("required_spec", {})["rebuilt_audit"] = {
                    "schema_grid_verified": f"{rep['schema_grid_verified_count']}/{rep['rebuilt_count']}",
                    "manifest_scl_verified": f"{rep['manifest_scl_verified_count']}/{rep['rebuilt_count']}",
                    "original_bytes_found": f"{rep['original_bytes_found_count']}/{rep['rebuilt_count']}",
                    "pixel_exact_verified": f"{rep['pixel_exact_verified_count']}/{rep['rebuilt_count']}",
                    "conclusion": rep["pixel_equivalence_conclusion"],
                }
                if rep["gap_mb_exact_001_status"] == "resolved" and verified_total >= rep["total_scenes"]:
                    advance(g, "validating",
                            f"回传原始对象字节并完成逐像元等价核对：{verified_total}/{rep['total_scenes']}",
                            evidence="rebuilt_equivalence_audit.json")
                    advance(g, "resolved",
                            "54/54 场景已通过原哈希一致或原始字节逐像元零误差核对",
                            evidence="rebuilt_equivalence_audit.json")
                    append_jsonl(run.run_dir / "gap_receipts.jsonl", {
                        "gap_id": "GAP-MB-EXACT-001", "event": "original_bytes_pixel_equivalence_closed",
                        "verified": verified_total, "at": now_iso(),
                    })
        write_gaps(run.root, run.run_dir, gaps_doc)

    # 同步刷新 local_hash_search.json（包含全部待还原原哈希）
    mb = json.loads((run.root / "data/yantai_open_cache/mining_belt/manifest_2022_2026.json").read_text("utf-8"))
    targets = {
        s["scene_id"]: s["sha256"]
        for s in (mb.get("scenes") or [])
        if s.get("sha256") and any(ps["scene_id"] == s["scene_id"] for ps in rep["scenes"])
    }
    scan_dirs = [run.root / "data/yantai_open_cache", run.root / "data/yantai_2025", run.root / "data/yantai_2025_v2"]
    if orig_dir:
        scan_dirs.insert(0, orig_dir if orig_dir.is_absolute() else (run.root / orig_dir).resolve())
    search = run.adapter.search_local_by_hash(targets, scan_dirs)
    write_json(run.run_dir / "local_hash_search.json", search)

    print(json.dumps({
        "run_id": args.run_id,
        "exact_count": rep["exact_count"],
        "rebuilt_count": rep["rebuilt_count"],
        "schema_grid_verified": rep["schema_grid_verified_count"],
        "manifest_scl_verified": rep["manifest_scl_verified_count"],
        "original_bytes_found": rep["original_bytes_found_count"],
        "pixel_exact_verified": rep["pixel_exact_verified_count"],
        "gap_mb_exact_001_status": rep["gap_mb_exact_001_status"],
        "mpc_checks": len(rep["cross_provider_mpc_checks"]),
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
