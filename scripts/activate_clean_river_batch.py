"""方案 1：把隔离重跑的干净河道批次切换为 nrt_latest，旧批次移入 quarantine。

前置：scripts/rerun_river_20261203.py 成功。

动作：
  1) 旧 data/yantai_river/nrt_latest -> data/yantai_river/quarantine_20261203_batch；
  2) 干净批次 candidates_* / manifest / observations 写入 nrt_latest；
  3) manifest 补齐 target_date / baseline_date / crs / counts；
  4) runs.json 指向本机绝对路径，状态 accepted；
  5) 校验 manifest 与候选 ID 唯一性。
"""
from __future__ import annotations

import json
import shutil
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.yantai_nrt import _observation_segments  # noqa: E402
from mining_watch import multisource, quality_gates  # noqa: E402

SOURCE = config.DATA / "yantai_river" / "rerun_20261203_clean"
TARGET = config.DATA / "yantai_river" / "nrt_latest"
QUARANTINE = config.DATA / "yantai_river" / "quarantine_20261203_batch"
AS_OF = "2026-12-03"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def main() -> int:
    if not (SOURCE / "manifest.json").is_file():
        print(f"缺少干净批次：{SOURCE}", file=sys.stderr)
        return 2
    manifest = _read(SOURCE / "manifest.json")
    observations = _read(SOURCE / "observations.json").get("items") or []
    candidates = _read(SOURCE / "candidates_river.geojson").get("features") or []
    if quality_gates.duplicate_ids(candidates):
        print("干净批次仍有重复 ID，拒绝切换", file=sys.stderr)
        return 3

    baseline_dates = sorted(str(o.get("baseline_at") or "")[:10]
                            for o in observations)
    baseline_dates = [d for d in baseline_dates if len(d) == 10]
    baseline_date = (baseline_dates[-1] if baseline_dates else
                     date.fromisoformat(AS_OF).replace(year=2025).isoformat())
    manifest.update({
        "run_id": "nrt_latest",
        "platform": "river",
        "status": "accepted",
        "as_of": AS_OF,
        "target_date": AS_OF,
        "baseline_date": baseline_date,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {
            "sentinel2": "Earth Search L2A 反射率 0~1；PB>=04.00 已按 BOA_ADD_OFFSET 归一"
        },
        "counts": {
            "sand": sum(1 for f in candidates
                        if (f.get("properties") or {}).get("target") == "sand"),
            "encroach": sum(1 for f in candidates
                            if (f.get("properties") or {}).get("target") == "encroach"),
            "water_anomaly": sum(1 for f in candidates
                                 if (f.get("properties") or {}).get("target") == "water_anomaly"),
        },
        "observations": observations,
        "limitations": [
            "河道三目标只输出物理活动线索，不是违法概率。",
            "缺口河段显式 gap_no_corridor，不回退 AOI 矩形框。",
            "旧 2026-12-03 批次已隔离到 quarantine_20261203_batch。",
        ],
    })

    if TARGET.exists() and any(TARGET.iterdir()) and not QUARANTINE.exists():
        shutil.move(str(TARGET), str(QUARANTINE))
    elif TARGET.exists() and QUARANTINE.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True, exist_ok=True)

    for name in ("candidates_river.geojson", "candidates_sand.geojson",
                 "candidates_encroach.geojson", "candidates_water_anomaly.geojson"):
        source = SOURCE / name
        if source.is_file():
            shutil.copy2(source, TARGET / name)
    (TARGET / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (TARGET / "river_observations.json").write_text(
        json.dumps({"segments": _observation_segments(observations)},
                   ensure_ascii=False, indent=1), encoding="utf-8")

    errors = multisource.validate_manifest(multisource.manifest_of(TARGET))
    if errors:
        print("manifest 校验失败：" + "；".join(errors), file=sys.stderr)
        return 4

    runs_path = config.DATA / "yantai_river" / "runs.json"
    runs = _read(runs_path) if runs_path.is_file() else {"runs": []}
    entry = {
        "run_id": "nrt_latest",
        "platform": "river",
        "status": "accepted",
        "as_of": AS_OF,
        "counts": manifest["counts"],
        "directory": str(TARGET.resolve()),
        "registered_at": manifest.get("created_at"),
        "batch_status": "clean",
    }
    runs["runs"] = [item for item in runs.get("runs") or []
                    if item.get("run_id") != "nrt_latest"] + [entry]
    runs_path.write_text(json.dumps(runs, ensure_ascii=False, indent=1),
                         encoding="utf-8")

    print(json.dumps({
        "target": str(TARGET),
        "quarantine": str(QUARANTINE),
        "counts": manifest["counts"],
        "unique_ids": len({(f.get("properties") or {}).get("id") for f in candidates}),
        "observations": len(observations),
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())