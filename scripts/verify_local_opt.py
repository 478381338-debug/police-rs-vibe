"""方案一本地优化验收：A3 日期/ID、A4 去重与分值、A5 融合口径。"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import river_models  # noqa: E402
from scripts.yantai_merge_multisource import fuse_candidates  # noqa: E402

A3 = ROOT / "outputs" / "方案一_陆地验证_20261206"
RIVER = ROOT / "data" / "yantai_river" / "nrt_latest" / "candidates_river.geojson"
AS_OF = "2026-12-03"


def _features(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8-sig")).get("features") or []


def main() -> int:
    land: list[dict] = []
    for path in sorted(A3.glob("candidates_land_*.geojson")):
        if "before" in path.name or "marked" in path.name:
            continue
        land.extend(_features(path))
    land_ids = [f["properties"]["id"] for f in land]
    future = [f["properties"]["id"] for f in land
              if str(f["properties"].get("observed_at"))[:10] > AS_OF]
    planned = Counter(str(f["properties"].get("window_end_planned"))
                      for f in land)
    migration = json.loads((A3 / "id_migration_map.json").read_text(
        encoding="utf-8"))

    river = _features(RIVER)
    deduped = river_models._dedup_river_candidates(river)
    scores = sorted(float((f.get("properties") or {}).get("rank_score") or 0)
                    for f in deduped)
    unique_scores = len(set(scores))

    events, _evidence, inputs = fuse_candidates(land, deduped, as_of=AS_OF)
    states = Counter(e.get("change_state") for e in events)
    river_events = [e for e in events if e.get("domain") == "river"]
    baseline = Counter(e.get("baseline_at") for e in river_events)
    zero_p2 = sum(1 for e in river_events
                  if (e.get("evidence_score") or 0) == 0
                  and e.get("priority") == "P2")
    report = {
        "land_candidates": len(land),
        "land_unique_ids": len(set(land_ids)),
        "future_dates": future,
        "window_end_planned": dict(planned),
        "migration_mapped": migration.get("mapped"),
        "migration_shifted": migration.get("shifted_unmatched"),
        "labeled_ids_without_mapping":
            (migration.get("label_impact") or {}).get(
                "labeled_ids_without_mapping"),
        "river_before": len(river),
        "river_after_dedup": len(deduped),
        "dedup_removed": len(river) - len(deduped),
        "unique_rank_scores": unique_scores,
        "rank_score_min": scores[0] if scores else None,
        "rank_score_max": scores[-1] if scores else None,
        "events": len(events),
        "gate": inputs.get("quality_gate"),
        "change_states": dict(states),
        "river_baseline": dict(baseline),
        "river_zero_score_p2": zero_p2,
    }
    print(json.dumps(report, ensure_ascii=False, indent=1))
    failed = bool(future or len(set(land_ids)) != len(land) or
                  len(deduped) != 95 or unique_scores < 2 or
                  zero_p2 or baseline.get("2026-12-03"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())