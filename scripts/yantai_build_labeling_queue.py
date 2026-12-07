"""生成烟台多源候选 60 条分层目视标注任务包（解锁 M0 -> M1 门禁）。

输出（全部位于 data/yantai_samples/，不覆写 verified_labels.csv）：
  - labeling_queue_60.csv     兼容 verified_labels.csv 表头，附加分层、特征与 Copernicus/Wayback 直链
  - labeling_queue_60.geojson 可直接拖入 ArcGIS Pro 3.5 / QGIS 叠加高分底图逐斑判读
  - README_标注操作指南.md    标注规范、truth_source 枚举与合并回 verified_labels.csv 命令

红线：只生成空白待标注任务表，绝不自动填充真值标签。
"""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import quality_gates  # noqa: E402

OUT_DIR = ROOT / "data" / "yantai_samples"
LATEST_PATH = ROOT / "data" / "yantai_releases" / "LATEST.json"
L1_GEE_LAND = ROOT / "data" / "yantai_layers" / "L1_optical_change" / "20261204-151018-gee-ae65" / "candidates_land.geojson"
RIVER_DIR = ROOT / "data" / "yantai_river" / "nrt_latest"
ACONTROL_CANDIDATES = ROOT / "data" / "yantai_stage2" / "_final_0520" / "2025-05-20" / "harmonic" / "candidates.geojson"
ACONTROL_FALLBACK = ROOT / "data" / "yantai_stage2" / "_wp2_smoke" / "2025-05-20" / "same-date" / "candidates.geojson"
KNOWN_SITES_COORDS = {
    "YT-007": (120.23434, 37.13838, "laizhou", "存量老采坑（annual_positive=true，轨3 boundary=67.1 m Top-1）"),
    "B-quarry-1": (120.30465, 37.11278, "laizhou", "坡地条带状裸带（7月大部返绿，待高分复核中心）"),
    "B-quarry-2": (120.33115, 37.11626, "laizhou", "梯田/大棚镶嵌（6-7月快返绿，WP-1判相邻农事清表）"),
}


def _centroid_lonlat(geom: dict[str, Any] | None, fallback: Any = None) -> tuple[float | None, float | None]:
    if isinstance(fallback, (list, tuple)) and len(fallback) == 2:
        try:
            return round(float(fallback[0]), 6), round(float(fallback[1]), 6)
        except (TypeError, ValueError):
            pass
    if not geom:
        return None, None
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return None, None
    if gtype == "Point":
        return round(float(coords[0]), 6), round(float(coords[1]), 6)
    pts: list[tuple[float, float]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, (list, tuple)) and len(node) >= 2 and isinstance(node[0], (int, float)):
            pts.append((float(node[0]), float(node[1])))
        elif isinstance(node, (list, tuple)):
            for child in node:
                _walk(child)

    _walk(coords)
    if not pts:
        return None, None
    lon = sum(p[0] for p in pts) / len(pts)
    lat = sum(p[1] for p in pts) / len(pts)
    return round(lon, 6), round(lat, 6)


def _cdse_url(lon: float | None, lat: float | None, date_str: str = "2025-05-20") -> str:
    if lon is None or lat is None:
        return ""
    return (
        f"https://browser.dataspace.copernicus.eu/?zoom=15&lat={lat:.5f}&lng={lon:.5f}"
        f"&fromTime={date_str}T00%3A00%3A00.000Z&toTime={date_str}T23%3A59%3A59.999Z"
        f"&datasetId=S2_L2A_CDAS"
    )


def _wayback_url(lon: float | None, lat: float | None) -> str:
    if lon is None or lat is None:
        return ""
    return f"https://livingatlas.arcgis.com/wayback/#active=25982&mapCenter={lon:.5f}%2C{lat:.5f}%2C16"


def _load_json(path: Path) -> Any:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _event_meta_map() -> dict[str, dict[str, Any]]:
    latest = _load_json(LATEST_PATH) or {}
    run_id = latest.get("active_run_id")
    if not run_id:
        return {}
    snap = _load_json(ROOT / "data" / "yantai_releases" / run_id / "events_snapshot.json") or {}
    items = snap.get("items") if isinstance(snap, dict) else snap
    return {str(it.get("id")): it for it in (items or []) if isinstance(it, dict) and it.get("id")}


def _pick_evenly(items: list[dict[str, Any]], k: int, key_fn) -> list[dict[str, Any]]:
    if len(items) <= k:
        return list(items)
    ordered = sorted(items, key=key_fn, reverse=True)
    if k <= 1:
        return ordered[:k]
    step = (len(ordered) - 1) / (k - 1)
    idxs = sorted({round(i * step) for i in range(k)})
    chosen = [ordered[i] for i in idxs]
    seen = {id(x) for x in chosen}
    for x in ordered:
        if len(chosen) >= k:
            break
        if id(x) not in seen:
            chosen.append(x)
            seen.add(id(x))
    return chosen[:k]


def build_queue(out_dir: Path = OUT_DIR) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ev_map = _event_meta_map()
    rows: list[dict[str, Any]] = []
    geo_features: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(
        event_id: str,
        stratum: str,
        aoi: str,
        area_ha: float | None,
        lon: float | None,
        lat: float | None,
        priority: str,
        score: Any,
        hint: str,
        geom: dict[str, Any] | None,
        capture_hint: str = "2025-05-20",
    ) -> None:
        if event_id in seen_ids:
            return
        seen_ids.add(event_id)
        row = {
            # 前 9 列与 verified_labels.csv 严格一致（label 等人工留空）
            "event_id": event_id,
            "sensor": "",
            "sensor_gsd_m": "",
            "capture_date": "",
            "label": "",
            "reason_code": "",
            "reviewer": "",
            "note": "",
            "truth_source": "",
            # 辅助判读列
            "stratum": stratum,
            "aoi": aoi,
            "area_ha": round(float(area_ha), 3) if area_ha is not None else "",
            "lon": lon if lon is not None else "",
            "lat": lat if lat is not None else "",
            "evidence_priority": priority,
            "evidence_score": score if score is not None else "",
            "context_hint": hint,
            "copernicus_url": _cdse_url(lon, lat, capture_hint),
            "wayback_url": _wayback_url(lon, lat),
            # 三层分治标签（人工填写；监督目标只允许 window_change）
            "geomorph_history": "",
            "window_change": "",
            "compliance_status": "",
        }
        rows.append(row)
        feature_geom = geom
        if feature_geom is None and lon is not None and lat is not None:
            feature_geom = {"type": "Point", "coordinates": [lon, lat]}
        if feature_geom is not None:
            geo_features.append({
                "type": "Feature",
                "geometry": feature_geom,
                "properties": {k: v for k, v in row.items() if k not in ("copernicus_url", "wayback_url")},
            })

    # 1) 全部 29 条 GEE 陆地采矿候选（跨 5 陆地 AOI，覆盖高/中/低分）
    land_fc = _load_json(L1_GEE_LAND) or {}
    for feat in land_fc.get("features") or []:
        p = feat.get("properties") or {}
        cid = str(p.get("id") or "")
        if not cid:
            continue
        ev = ev_map.get(cid) or {}
        lon, lat = _centroid_lonlat(feat.get("geometry"), p.get("center_lonlat") or ev.get("center_lonlat"))
        aoi = str(p.get("aoi") or ev.get("aoi") or "unknown")
        area = p.get("area_ha") if p.get("area_ha") is not None else ev.get("area_ha")
        prio = str(ev.get("evidence_priority") or p.get("evidence_priority") or "")
        score = ev.get("evidence_score")
        hint = (
            f"BSI={p.get('BSI')}, r_bsi={p.get('r_bsi')}, d_ndvi={p.get('d_ndvi')}, "
            f"alarm_scenes={p.get('alarm_scenes')}, span_days={p.get('span_days')}"
        )
        _add(cid, "land_gee_candidate", aoi, area, lon, lat, prio, score, hint, feat.get("geometry"), "2026-12-01")

    # 2) 3 个已知矿点/对照点
    for sid, (lon, lat, aoi, note) in KNOWN_SITES_COORDS.items():
        _add(sid, "known_site_ref", aoi, None, lon, lat, "REF", "", note, None, "2025-05-20")

    # 3) 15 条河道三目标分层抽样（sand 7 + encroach 5 + water_anomaly 3）
    river_manifest = _load_json(RIVER_DIR / "manifest.json") or {}
    river_blocked = quality_gates.batch_manifest_quarantine_reasons(river_manifest)
    if river_blocked:
        print(f"[gate] 河道批次隔离中，拒绝生成 M1 样本池：{river_blocked}",
              file=sys.stderr)
        return {
            "status": "blocked_quarantined_river_batch",
            "blocked_reasons": river_blocked,
            "river_dir": str(RIVER_DIR),
            "note": ("隔离批次不得进入 M1 样本池；改用验收通过的干净重跑批次"
                     "（data/yantai_river/rerun_20261203_clean）后重建。"),
        }
    river_quotas = [
        ("candidates_sand.geojson", "river_sand", 7),
        ("candidates_encroach.geojson", "river_encroach", 5),
        ("candidates_water_anomaly.geojson", "river_water_anomaly", 3),
    ]
    for fname, stratum, quota in river_quotas:
        fc = _load_json(RIVER_DIR / fname) or {}
        feats = fc.get("features") or []
        # 批次健康门禁：越界光谱/退化走廊候选不得进入 M1 样本池。
        healthy: list[dict] = []
        for feat in feats:
            ok, _reasons = quality_gates.feature_health(feat.get("properties") or {})
            if ok:
                healthy.append(feat)
        if len(healthy) != len(feats):
            print(f"[gate] {fname}: 剔除 {len(feats) - len(healthy)} 条不健康候选",
                  file=sys.stderr)
        feats = healthy
        picked = _pick_evenly(
            feats, quota,
            key_fn=lambda f: float((f.get("properties") or {}).get("area_ha") or (f.get("properties") or {}).get("score") or 0),
        )
        for feat in picked:
            p = feat.get("properties") or {}
            cid = str(p.get("id") or "")
            if not cid:
                continue
            ev = ev_map.get(cid) or {}
            lon, lat = _centroid_lonlat(feat.get("geometry"), p.get("center_lonlat") or ev.get("center_lonlat"))
            aoi = str(p.get("aoi") or p.get("river") or ev.get("aoi") or "river")
            area = p.get("area_ha") if p.get("area_ha") is not None else ev.get("area_ha")
            hint = f"type={p.get('target_type') or p.get('layer') or stratum}, whitelist={p.get('whitelist_status')}"
            _add(cid, stratum, aoi, area, lon, lat, str(ev.get("evidence_priority") or ""), ev.get("evidence_score"), hint, feat.get("geometry"), "2026-12-01")

    # 4) 补足至 60 条：从 A_control 农田负对照抽取难负样本（13 条）
    need = max(0, 60 - len(rows))
    ac_fc = _load_json(ACONTROL_CANDIDATES) or _load_json(ACONTROL_FALLBACK) or {}
    ac_feats = [
        f for f in (ac_fc.get("features") or [])
        if (f.get("properties") or {}).get("aoi") == "A_control"
    ]
    if len(ac_feats) < need and ACONTROL_FALLBACK.is_file():
        fb_fc = _load_json(ACONTROL_FALLBACK) or {}
        seen_ac = {str((f.get("properties") or {}).get("id")) for f in ac_feats}
        for f in fb_fc.get("features") or []:
            p = f.get("properties") or {}
            if p.get("aoi") == "A_control" and str(p.get("id")) not in seen_ac:
                ac_feats.append(f)
    for idx, feat in enumerate(_pick_evenly(ac_feats, need, key_fn=lambda f: float((f.get("properties") or {}).get("area_ha") or 0)), start=1):
        p = feat.get("properties") or {}
        cid = str(p.get("id") or f"ACTRL-20250520-{idx:03d}")
        if cid in seen_ids:
            cid = f"ACTRL-20250520-{idx:03d}"
        lon, lat = _centroid_lonlat(feat.get("geometry"), p.get("center_lonlat"))
        area = p.get("area_ha")
        hint = f"A_control农田负对照候选; track={p.get('track')}, z={p.get('z_max') or p.get('z')}"
        _add(cid, "a_control_neg_ref", "A_control", area, lon, lat, "CTRL", "", hint, feat.get("geometry"), "2025-05-20")

    csv_path = out_dir / "labeling_queue_60.csv"
    fieldnames = list(rows[0].keys()) if rows else []
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)

    geojson_path = out_dir / "labeling_queue_60.geojson"
    geojson_path.write_text(
        json.dumps({"type": "FeatureCollection", "name": "yantai_labeling_queue_60", "features": geo_features},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    counts_stratum = Counter(r["stratum"] for r in rows)
    counts_aoi = Counter(r["aoi"] for r in rows)
    guide = (
        "# 烟台 60 条分层目视标注操作指南（解锁 M0 -> M1）\n\n"
        f"- **总条目**：`{len(rows)}` 条（`labeling_queue_60.csv` + `labeling_queue_60.geojson`）\n"
        f"- **分层构成**：`{dict(counts_stratum)}`\n"
        f"- **AOI 分布**：`{dict(counts_aoi)}`\n"
        "- **解锁 M1 最低门槛**：`total >= 20` 且 `positive >= 10`、`negative >= 10`，且至少覆盖 3 个 AOI（供分层空间块 CV 验证）。\n\n"
        "## 三层分治标签\n\n"
        "除 `label` 外须填 `geomorph_history`（present/absent/unknown）、`window_change`（change/no_change/unknown）、`compliance_status`（permitted/boundary_crossing/unlicensed/unknown）；监督模型只学习 `window_change`，`compliance_status` 需执法台账，无台账填 `unknown`。\n\n"
        "## 操作步骤\n\n"
        "1. 在 **ArcGIS Pro 3.5** / **QGIS** 中拖入 `labeling_queue_60.geojson`，叠加 GF-1/GF-2（`gscloud.cn` 下载）或 Esri World Imagery Wayback / 天地图历史高分底图；也可直接点击 CSV 内 `wayback_url` / `copernicus_url` 在浏览器跳转。\n"
        "2. 填写人工判读列（保持 `verified_labels.csv` 表头一致）：\n"
        "   - `sensor`：`GF-2` / `GF-1` / `Wayback-Maxar` / `Sentinel-2`\n"
        "   - `sensor_gsd_m`：`0.8` / `2.0` / `0.5` / `10.0`\n"
        "   - `capture_date`：实际高分影像日期 `YYYY-MM-DD`\n"
        "   - `label`：`positive`（可见采坑/剥离台阶/排土场/堆砂作业面）或 `negative`（农事清表/大棚/合法施工/耀斑/自然裸岩）；拿不准留空勿硬猜\n"
        "   - `reason_code`：`MINE_PIT` / `MINE_STOCKPILE` / `SAND_BARGE` / `AGRI_CLEARING` / `GREENHOUSE` / `CONSTRUCTION` / `WATER_GLINT` / `NATURAL_BARE`\n"
        "   - `reviewer`：判读人姓名或代号\n"
        "   - `note`：前后两期可见形态变化简述；记录实际使用的 Wayback 释放版\n"
        "   - `truth_source`：`gf2_visual` / `gf1_visual` / `highres_visual_wayback`（**严禁把遥感目视标成 `field`**；仅实地/无人机核查才填 `field_survey`）\n"
        "   - `geomorph_history` / `window_change` / `compliance_status`：按三层分治标签填写\n"
        "3. 将已填完行追加到 `data/yantai_samples/verified_labels.csv`（保留 `stratum` 与三层字段），运行门禁校验：\n"
        "   ```powershell\n"
        "   .venv\\Scripts\\python.exe scripts\\yantai_model_gate.py --labels data\\yantai_samples\\verified_labels.csv\n"
        "   .venv\\Scripts\\python.exe scripts\\yantai_model_gate.py --features data\\yantai_samples\\features_m1.csv --model centroid\n"
        "   .venv\\Scripts\\python.exe scripts\\yantai_model_gate.py --features data\\yantai_samples\\features_m1.csv --model logistic\n"
        "   ```\n"
    )
    (out_dir / "README_标注操作指南.md").write_text(guide, encoding="utf-8")
    return {
        "total": len(rows),
        "strata": dict(counts_stratum),
        "aois": dict(counts_aoi),
        "csv": str(csv_path),
        "geojson": str(geojson_path),
    }


if __name__ == "__main__":
    print(json.dumps(build_queue(), ensure_ascii=False, indent=2))
