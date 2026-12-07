"""方案 1/2：用干净河道批 + 重算陆地批 + 低支撑 InSAR 门控，发布新版本。

前置：先运行
  scripts/rerun_river_20261203.py
  scripts/gee_land_raster_to_candidates.py --src data/yantai_gee/inbox/20261203 \
      --out outputs/方案2_陆地重算_20261206

本脚本：
  1) 读取重算陆地与隔离重跑河道，过批次健康门禁；
  2) 把 L4 的 1–2 px / <180 天 InSAR 条目降级为 low_spatial_support（F10 封顶 0.33）；
  3) 写新 L1 版本 + 发布新 release（不覆盖历史版本）；
  4) 输出新 run_id 供 audit.py 使用。

用法：
  .venv\\Scripts\\python.exe scripts/publish_clean_release_20261206.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import config, yantai_layers, yantai_release  # noqa: E402
from app.yantai_nrt import _commit_l1_from_payload  # noqa: E402
from mining_watch import layer_features, quality_gates  # noqa: E402
from scripts.yantai_merge_multisource import fuse_candidates  # noqa: E402

_A3_LAND = ROOT / "outputs" / "方案一_陆地验证_20261206"
LAND_DIR = _A3_LAND if _A3_LAND.is_dir() else ROOT / "outputs" / "方案2_陆地重算_20261206"
RIVER_DIR = config.DATA / "yantai_river" / "rerun_20261203_clean"
AS_OF = "2026-12-03"


def _features(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data.get("features") or []


def _load_land() -> list[dict]:
    out: list[dict] = []
    for path in sorted(LAND_DIR.glob("candidates_land_*.geojson")):
        # 只取按 AOI 产出的文件，排除 before_degrade / marked_degraded 对照副本。
        if "before_degrade" in path.name or "marked" in path.name:
            continue
        out.extend(_features(path))
    return out


def _load_river() -> list[dict]:
    return _features(RIVER_DIR / "candidates_river.geojson")


def _load_observations() -> list[dict]:
    data = json.loads((RIVER_DIR / "observations.json").read_text(encoding="utf-8"))
    return data.get("items") or []


def _downcast_low_support_insar() -> dict:
    entry = yantai_layers.active_entry("L4_sar_insar")
    if not entry:
        return {"status": "no_active_L4"}
    directory = Path(entry.get("directory") or entry.get("dir"))
    source = directory / "insar_f10.json"
    data = json.loads(source.read_text(encoding="utf-8-sig"))
    items = data.get("items") or {}
    span = float(((data.get("meta") or {}).get("baseline_days")) or 0) or None
    downcast = 0
    for item in items.values():
        try:
            pixels = int(item.get("area_pixels"))
        except (TypeError, ValueError):
            pixels = None
        low = ((pixels is not None and pixels <= 2)
               or (span is not None and span < 180.0))
        if not low:
            continue
        downcast += 1
        strength = item.get("strength")
        if strength is not None:
            item["strength"] = min(float(strength), 0.33)
            item["f10_disp"] = item["strength"]
        item["f10_ccd"] = None
        item["valid_pixel_count"] = pixels
        item["span_days"] = span
        item["low_spatial_support"] = True
        item["velocity_semantics"] = "短基线 LOS 视线向位移速率估算（非年垂直沉降）"
        item["note"] = ("low_spatial_support：有效相干像元 %s≤2 或跨度 %s 天<180；"
                        "仅作辅助参考，F10 不超过 0.33" % (pixels, span))
    # A3 稳定 ID 迁移：≤300 m 映射的旧 F10 才能挂到新 ID；漂移超限的不继承。
    remapped = 0
    migration_path = _A3_LAND / "id_migration_map.json"
    if migration_path.is_file():
        migration = json.loads(migration_path.read_text(encoding="utf-8"))
        old_to_new = {item["legacy_id"]: item["new_id"]
                      for item in migration.get("mappings") or []}
        migrated: dict = {}
        for key, item in items.items():
            old_id = str(item.get("event_id") or key)
            new_id = old_to_new.get(old_id)
            if new_id:
                item["event_id"] = new_id
                item["legacy_event_id"] = old_id
                item["id_migration_status"] = "mapped"
                migrated[new_id] = item
                remapped += 1
            else:
                migrated[key] = item
        items = migrated
        data["items"] = items
    with tempfile.TemporaryDirectory(dir=ROOT / ".tmp") as td:
        target = Path(td) / "insar_f10.json"
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                          encoding="utf-8")
        info = yantai_layers.write_version(
            "L4_sar_insar", {"insar_f10.json": target},
            source=str(entry.get("source") or "cdse"),
            data_date=str(entry.get("data_date") or AS_OF),
            manifest={
                "source": str(entry.get("source") or "cdse"),
                "data_date": str(entry.get("data_date") or AS_OF),
                "low_spatial_support_downcast": downcast,
                "id_migration_remapped": remapped,
                "limitations": [
                    "1–2 个有效相干像元或 <180 天跨度：F10 封顶 0.33，禁止年化垂直沉降表述。",
                    "仅 ≤300 m 质心映射的旧 F10 迁移到稳定 ID；漂移超限不继承。",
                ],
            },
        )
        yantai_layers.activate("L4_sar_insar", info["version"])
    return {"status": "ok", "version": info["version"], "downcast": downcast,
            "remapped": remapped, "span_days": span}


def main() -> int:
    land = _load_land()
    river = _load_river()
    observations = _load_observations()
    if not land:
        print(f"缺少陆地重算结果：{LAND_DIR}", file=sys.stderr)
        return 2
    if not river:
        print(f"缺少干净河道重跑结果：{RIVER_DIR}", file=sys.stderr)
        return 2
    gate = quality_gates.filter_features(land + river)
    kept, health = gate
    if health["rejected_count"]:
        print(json.dumps(health, ensure_ascii=False, indent=2))
        print("健康门禁拒绝了候选，停止发布", file=sys.stderr)
        return 3
    if quality_gates.duplicate_ids(kept):
        print("候选 ID 不唯一，停止发布", file=sys.stderr)
        return 3

    insar_result = _downcast_low_support_insar()
    events, _evidence, inputs = fuse_candidates(
        land, river, as_of=AS_OF,
        layers=layer_features.active_layers())
    if inputs.get("quality_gate", {}).get("rejected"):
        print(json.dumps(inputs["quality_gate"], ensure_ascii=False, indent=2),
              file=sys.stderr)
        print("多源合并健康门禁拒绝了候选，停止发布", file=sys.stderr)
        return 3

    l1 = _commit_l1_from_payload(kept, observations,
                                 source="earth-search", data_date=AS_OF)
    run_id = f"yt-nrt-{datetime.now():%Y%m%d-%H%M%S}-layers-clean"
    published = yantai_release.publish(
        run_id=run_id, trigger="rerun_clean_20261203",
        source_as_of=AS_OF, scenes=[], observations=observations,
        candidates=kept, events=events, sync_db=False,
        manifest_extra={
            "slot_snapshot": yantai_layers.snapshot(),
            "clean_rebuild": {
                "river_batch": "rerun_20261203_clean",
                "river_count": sum(1 for f in kept
                                   if str((f.get("properties") or {}).get("channel")) == "river"),
                "land_batch": "outputs/方案2_陆地重算_20261206",
                "land_count": sum(1 for f in kept
                                  if str((f.get("properties") or {}).get("channel")) != "river"),
                "quarantined_batch": "quarantined_20261203_batch",
            },
        },
    )
    payload = {
        "run_id": run_id,
        "ok": published.get("ok"),
        "l1_version": l1.get("version"),
        "land": sum(1 for f in kept
                    if str((f.get("properties") or {}).get("channel")) != "river"),
        "river": sum(1 for f in kept
                     if str((f.get("properties") or {}).get("channel")) == "river"),
        "events": len(events),
        "health_gate": health,
        "insar": insar_result,
        "warnings": len(published.get("gate", {}).get("warnings") or []),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if published.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())