"""按年度合成口径重算既有证据包的 verification 状态。

单景影像只作目视对照；持续活动判定以年度合成（候选属性）为准：
  persistent = candidate.persistent_2026 且 albedo_2026 ≥ 0.22
  expanded   = candidate.delta_albedo_2025 ≥ 0.04
两者同时满足 → verified_2025_2026；仅 persistent → verified_2026_persistent；
否则 nrt_candidate。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_reverify_evidence.py
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "yantai_verified_2025_2026"


def main() -> None:
    counts: dict[str, int] = {}
    for path in sorted(BASE.glob("*/evidence.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        props = doc.get("candidate") or {}
        alb = props.get("albedo_2026")
        delta = props.get("delta_albedo_2025")
        if delta is None and props.get("albedo_2024") is not None                 and props.get("albedo_2025") is not None:
            delta = round(float(props["albedo_2025"]) - float(props["albedo_2024"]), 4)
        persistent = bool(props.get("persistent_2026")) and alb is not None and float(alb) >= 0.22
        expanded = delta is not None and float(delta) >= 0.04
        if persistent and expanded:
            status = "verified_2025_2026"
            rule = ("年度合成：2026 仍为亮色采石面(albedo≥0.22)，"
                    "且 2025 相对 2024 albedo 增幅≥0.04")
        elif persistent:
            status = "verified_2026_persistent"
            rule = "年度合成：2026 仍为采石面，但 2025 增幅不足；按持续活动登记"
        else:
            status = "nrt_candidate"
            rule = "年度合成：2026 未保持采石面，不能作为 2025–2026 持续事件"
        doc["verification"] = {
            "status": status,
            "source": "annual_composite",
            "rule": rule,
            "annual_albedo_2026": alb,
            "annual_delta_albedo_2025": delta,
            "scene_type": props.get("scene_type"),
            "annual_ndvi_2025": props.get("ndvi_2025"),
            "t3_albedo_patch": (doc.get("verification") or {}).get("t3_albedo_patch"),
            "t3_ndvi_patch": (doc.get("verification") or {}).get("t3_ndvi_patch"),
        }
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        counts[status] = counts.get(status, 0) + 1
        print(f"{doc['event_id']}: {status}")
    print(json.dumps(counts, ensure_ascii=False))


if __name__ == "__main__":
    main()