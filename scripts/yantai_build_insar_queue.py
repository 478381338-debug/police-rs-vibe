"""生成 InSAR 长基线作业队列（ASF HyP3）。

对每个已检验采矿图斑给出：
  - 中心点与 1 km 缓冲 bbox；
  - 两个低植被窗口（2025-11→2026-03、2026-11→今）；
  - 长基线要求：`--min-days 180 --max-days 400`，单组不混轨。

输出：
  - `data/yantai_samples/insar_queue_20261209.csv`
  - `data/yantai_samples/README_InSAR长基线_20261209.md`

说明：本机未配置 Earthdata 凭据且外网 HTTPS 当前不可达，队列先生成；
网络恢复后按 README 的 dry-run → 分组提交 → 下载 三步执行。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_build_insar_queue.py
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "data" / "yantai_verified_2025_2026"
CSV_OUT = ROOT / "data" / "yantai_samples" / "insar_queue_20261209.csv"
README_OUT = ROOT / "data" / "yantai_samples" / "README_InSAR长基线_20261209.md"

WINDOWS = ("2025-11-01:2026-03-31", "2026-11-01:2026-12-31")


def main() -> None:
    rows = []
    for path in sorted(EVIDENCE.glob("*/evidence.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        verify = doc.get("verification") or {}
        if verify.get("status") not in ("verified_2025_2026",
                                        "verified_2026_persistent"):
            continue
        props = doc.get("candidate") or {}
        lon, lat = props["centroid_lonlat"]
        bbox = [round(lon - 0.01, 5), round(lat - 0.008, 5),
                round(lon + 0.01, 5), round(lat + 0.008, 5)]
        rows.append({
            "event_id": props["event_id"],
            "aoi": props.get("aoi") or "mining_belt",
            "scene_type": props.get("scene_type") or "S1_expand",
            "lon": round(lon, 6),
            "lat": round(lat, 6),
            "bbox_wgs84": ",".join(str(v) for v in bbox),
            "windows": ";".join(WINDOWS),
            "min_days": 180,
            "max_days": 400,
            "min_coherent_px": 10,
            "group_rule": "同 flightDirection+relativeOrbit+path+frame，不混轨",
            "status": "queued",
            "blocker": "缺 EARTHDATA_USERNAME/PASSWORD；外网 HTTPS 不可达",
        })
    rows.sort(key=lambda r: (r["aoi"], -float(r["lat"])))
    CSV_OUT.parent.mkdir(parents=True, exist_ok=True)
    with CSV_OUT.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else
                                ["event_id"])
        writer.writeheader()
        writer.writerows(rows)

    README_OUT.write_text(
        "# InSAR 长基线作业队列（2026-12-09）\n\n"
        f"- 点位：{len(rows)} 个已检验/持续采石图斑（`{CSV_OUT.relative_to(ROOT)}`）\n"
        "- 目标：`span ≥ 180 天`、有效相干像元 `≥ 10 px`，输出 LOS 形变与失相干（F10）\n\n"
        "## 当前阻塞\n\n"
        "1. 本机 `.env` 无 `EARTHDATA_USERNAME/PASSWORD`，`~/.netrc` 也未配置；\n"
        "2. 外网 HTTPS（ASF/GEE/AWS）当前全部连接重置，需网络恢复后执行。\n\n"
        "## 执行步骤\n\n"
        "```bash\n"
        "# 1) 先干跑：只检索 S1 SLC 轨道分组与候选对，不提交\n"
        ".venv\\Scripts\\python.exe scripts/insar_hyp3_submit.py --dry-run \\\n"
        "  --aois mining_belt --window 2025-11-01:2026-03-31 \\\n"
        "  --min-days 180 --max-days 400\n\n"
        "# 2) 按干跑输出的组号提交 1–2 对试验\n"
        ".venv\\Scripts\\python.exe scripts/insar_hyp3_submit.py --submit \\\n"
        "  --group 1 --max-pairs 2 --no-watch\n\n"
        "# 3) 续跑、下载并统计相干像元\n"
        ".venv\\Scripts\\python.exe scripts/insar_hyp3_submit.py --watch-only\n"
        "```\n\n"
        "## 判定口径\n\n"
        "- 单轨 LOS 不是垂直沉降，报告中不得写“沉降 X 米”；\n"
        "- 相干像元 <10 px 的图斑不回填 F10，保持 `暂不评估`；\n"
        "- 长基线对跨越 2025/2026，可同时佐证“持续扰动”，不单独定性违法。\n",
        encoding="utf-8")
    print(json.dumps({"points": len(rows),
                      "csv": str(CSV_OUT.relative_to(ROOT)),
                      "readme": str(README_OUT.relative_to(ROOT))},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()