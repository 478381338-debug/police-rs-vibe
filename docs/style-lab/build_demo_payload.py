"""生成 /sixg 皮肤选型用的演示数据（仅用于 docs/style-lab 截图，不进入产品流程）。

当前 data/sixg_demo/before.png 与 after.png 差异过小，真实检测返回 0 个候选图斑，
导致 /api/sixg/demo 抛 500、页面无法填充。这里用一份固定候选列表替换检测结果，
其余（6G 网络指标、编排、法条检索、报告、时间线）全部走 app.sixg_api 的真实代码。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import sixg_api as S  # noqa: E402

BBOX = [108.5688, 41.7459, 109.9199, 42.2504]
W, H = 1024, 512

RAW = [
    # (x, y, w, h, 类别, 置信度, 面积公顷, 亮度变化, 植被变化)
    (612, 96, 78, 54, "疑似采矿/取土", 0.91, 118.4, 0.184, -0.132),
    (736, 208, 62, 44, "裸土/建设扰动", 0.86, 74.2, 0.121, -0.084),
    (498, 262, 46, 38, "裸土/建设扰动", 0.82, 41.6, 0.104, -0.061),
    (820, 330, 88, 60, "疑似采矿/取土", 0.79, 132.8, 0.147, -0.108),
    (388, 128, 40, 34, "裸土/建设扰动", 0.74, 28.3, 0.087, -0.043),
    (668, 386, 54, 42, "裸土/建设扰动", 0.71, 39.9, 0.078, -0.037),
]

rows = []
for idx, (x, y, w, h, klass, conf, area, d_lum, d_exg) in enumerate(RAW, 1):
    rows.append({
        "id": f"P-{idx:02d}",
        "bbox": [x, y, w, h],
        "center_lonlat": [
            round(BBOX[0] + (x + w / 2) / W * (BBOX[2] - BBOX[0]), 5),
            round(BBOX[3] - (y + h / 2) / H * (BBOX[3] - BBOX[1]), 5),
        ],
        "area_ha": area,
        "confidence": conf,
        "class": klass,
        "score": round(0.50 + d_lum, 3),
        "delta_lum": d_lum,
        "delta_exg": d_exg,
        "change": f"亮度 {d_lum:+.3f} / 植被 {d_exg:+.3f}",
        "tile": (y // 128) * S.TILE_COLS + (x // 256),
    })

metrics = {
    "baseline_patches": 24,
    "ai_patches": len(rows),
    "high_confidence": sum(1 for r in rows if r["confidence"] >= 0.80),
    "mean_confidence": round(sum(r["confidence"] for r in rows) / len(rows), 2),
    "suppressed": 11,
    "threshold": 0.28,
    "inference_ms": 412.6,
    "total_area_ha": round(sum(r["area_ha"] for r in rows), 1),
}

detection = {
    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "profile": "full",
    "profile_label": S.PROFILES["full"]["label"],
    "model": S.PROFILES["full"]["model"],
    "images": {
        "before": {"date": "2023-10-08", "id": "S2B_MSIL2A_20231008T033629_R061_T49TCG", "cloud_pct": 0.65},
        "after": {"date": "2025-09-27", "id": "S2B_MSIL2A_20250927T033539_R061_T49TCG", "cloud_pct": 3.50},
    },
    "bbox": BBOX,
    "size": [W, H],
    "metrics": metrics,
    "tiles": {
        "total": S.TILE_COLS * S.TILE_ROWS,
        "sent": min(6, S.TILE_COLS * S.TILE_ROWS),
        "indices": [r["tile"] for r in rows],
        "order": [r["tile"] for r in rows],
    },
    "patches": rows,
    "overlay_url": "/api/sixg/asset/after_overlay.png",
    "heatmap_url": "/api/sixg/asset/diff_heatmap.png",
    "method": "全局粗筛 + ROI 瓦片精检：复用边缘基线影像，仅回传高变化瓦片；多特征融合与光照不变抑制",
    "disclaimer": "图斑为算法候选，面积按像元估算，需人工复核；6G 指标为数字孪生仿真。",
}

for profile in S.PROFILES:
    S._DETECTION_CACHE[profile] = detection

payloads = {name: S._demo(name) for name in S.PROFILE_BY_SCENARIO}
out = Path(__file__).with_name("demo_payload.json")
out.write_text(json.dumps(payloads, ensure_ascii=False), encoding="utf-8")
first = payloads["normal"]
print(f"wrote {out} ({out.stat().st_size} bytes), scenarios={list(payloads)}, "
      f"patches={len(first['detection']['patches'])}, timeline={len(first['timeline'])}, "
      f"laws={len(first['case']['legal'])}")