"""生成 D4 压缩协议与 D5 外业 30 点清单（不伪造任何标注）。

输出：
  1) `data/yantai_samples/blind60/sealed/second_review_ids.csv`
     按 stratum 分层抽 30%（每层 6/20）作为第二解译员抽检集；
  2) `data/yantai_samples/blind60/review/README_单人主解译_30%抽检.md`
     单人主解译 + 30% 背靠背抽检的压缩协议说明；
  3) `data/yantai_samples/field_verification_30_20261207.csv`
     15 个高优先新候选 + 15 个未报警随机对照，供外业回填；
  4) `data/yantai_samples/README_外业30点执行说明.md`

只生成任务与空表，不写任何 label / field 结果。
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SAMPLES = ROOT / "data" / "yantai_samples"
BLIND = SAMPLES / "blind60"
TASKS = BLIND / "review" / "blind_60_tasks.csv"
KEY = BLIND / "admin" / "blind_60_answer_key.csv"
NEW_CANDIDATES = ROOT / "outputs" / "方案二_D1验收_20261207" / "candidates"
QUEUE = SAMPLES / "labeling_queue_60.geojson"


def _csv(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _dist_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    import math

    lon1, lat1 = a
    lon2, lat2 = b
    dx = (lon1 - lon2) * 111_320 * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat1 - lat2) * 111_320
    return math.hypot(dx, dy)


def _load_candidates() -> list[dict]:
    out = []
    for path in sorted(NEW_CANDIDATES.glob("candidates_land_*.geojson")):
        for feature in json.loads(path.read_text(encoding="utf-8-sig")).get(
                "features") or []:
            props = feature.get("properties") or {}
            center = props.get("center_lonlat") or []
            if len(center) < 2:
                continue
            out.append({
                "id": props.get("id"),
                "aoi": props.get("aoi"),
                "lon": float(center[0]), "lat": float(center[1]),
                "area_ha": float(props.get("area_ha") or 0),
                "alarm_scenes": int(props.get("alarm_scenes") or 0),
                "r_bsi": float(props.get("r_bsi") or 0),
                "class": props.get("disturbance_class"),
            })
    return out


def _aoi_bboxes() -> dict[str, list[float]]:
    import yaml

    cfg = yaml.safe_load((ROOT / "config_yantai.yaml").read_text(encoding="utf-8"))
    out = {key: [float(v) for v in spec.get("bbox") or []]
           for key, spec in (cfg.get("aois") or {}).items()
           if key in ("zhaoyuan", "laizhou", "longkou", "penglai", "qixia")}
    out["p07_pilot"] = [120.185, 37.125, 120.245, 37.175]
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D4 压缩协议 + D5 外业 30 点")
    parser.add_argument("--seed", type=int, default=20261207)
    parser.add_argument("--second-review-ratio", type=float, default=0.30)
    args = parser.parse_args(argv)
    rng = random.Random(args.seed)

    # ---------------- D4：分层 30% 抽检 ----------------
    tasks = _csv(TASKS)
    key = {row["blind_id"]: row for row in _csv(KEY)}
    by_stratum: dict[str, list[str]] = {}
    for row in tasks:
        blind_id = row["blind_id"]
        stratum = (key.get(blind_id) or {}).get("stratum", "unknown")
        by_stratum.setdefault(stratum, []).append(blind_id)
    selected: list[dict] = []
    for stratum, ids in sorted(by_stratum.items()):
        n = max(1, round(len(ids) * args.second_review_ratio))
        for blind_id in sorted(rng.sample(sorted(ids), n)):
            selected.append({"blind_id": blind_id, "stratum": stratum})
    sealed_dir = BLIND / "sealed"
    sealed_dir.mkdir(parents=True, exist_ok=True)
    sealed_path = sealed_dir / "second_review_ids.csv"
    with sealed_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["blind_id", "stratum"])
        writer.writeheader()
        writer.writerows(selected)
    readme = BLIND / "review" / "README_双人背靠背标注.md"
    readme.write_text(f"""# 60 点位盲测 · 双人背靠背标注 + 第 3 人仲裁（方案二 D4 / H-2）

生成日期：{date.today().isoformat()}；质控抽检集：`sealed/second_review_ids.csv`
（{len(selected)} 条，按 stratum 分层，比例 {args.second_review_ratio:.0%}）。

## 执行

1. **解译员 A** 与 **解译员 B** 各自复制一份 `review/blind_60_tasks.csv`，在互不可见的前提下
   独立填写 `label`（`0/1/uncertain`）、`reason_code`、`decision_time_min`、`polygon_wkt`。
2. 两人一致率用 Cohen's Kappa 评估，要求 `>= 0.75`；低于门槛需复盘判读标准后重标分歧条目。
3. 全部分歧条目交 **第 3 名仲裁员**，依据多期高分影像定稿为唯一锁定版
   `review/blind_60_tasks.csv`；对账过程写入 `review/blind_60_reconciliation_template.csv`。
4. 标注锁定后，管理员把 `admin/blind_60_scores_frozen.csv` 复制为
   `review/blind_60_scores.csv`，执行：
   `scripts/yantai_blind60_score.py --scores review/blind_60_scores.csv --write-evidence`
   （任务表含 stratum/score/rank 会被整批作废）。
5. `sealed/second_review_ids.csv` 只作 30% 质控交叉抽检，不替代全量双人背靠背；
   抽检集含 stratum，属封存信息，不得交给任何解译员。

> 目视盲测不替代现地/无人机核查；`field_verified=0` 时不得称 M2。
""", encoding="utf-8")

    # ---------------- D5：外业 30 点 ----------------
    candidates = _load_candidates()
    bboxes = _aoi_bboxes()
    pool = sorted(candidates, key=lambda item: (
        item["alarm_scenes"], item["area_ha"]), reverse=True)
    picked: list[dict] = []
    for item in pool:
        if item["area_ha"] < 0.5:
            continue
        if any(_dist_m((item["lon"], item["lat"]),
                       (p["lon"], p["lat"])) < 800 for p in picked):
            continue
        picked.append(item)
        if len(picked) >= 15:
            break
    labels = []
    if QUEUE.is_file():
        for feature in json.loads(QUEUE.read_text(encoding="utf-8"))["features"]:
            props = feature["properties"]
            if props.get("lon") is not None and props.get("lat") is not None:
                labels.append((float(props["lon"]), float(props["lat"])))
    negatives: list[dict] = []
    attempts = 0
    while len(negatives) < 15 and attempts < 20000:
        attempts += 1
        aoi = rng.choice(list(bboxes))
        bbox = bboxes[aoi]
        lon = rng.uniform(bbox[0], bbox[2])
        lat = rng.uniform(bbox[1], bbox[3])
        if any(_dist_m((lon, lat), (c["lon"], c["lat"])) < 1000
               for c in candidates):
            continue
        if any(_dist_m((lon, lat), p) < 2000 for p in labels):
            continue
        if any(_dist_m((lon, lat), (n["lon"], n["lat"])) < 800
               for n in negatives):
            continue
        negatives.append({"id": f"FIELD-NEG-{len(negatives)+1:02d}", "aoi": aoi,
                          "lon": lon, "lat": lat})
    field_path = SAMPLES / f"field_verification_30_{date.today():%Y%m%d}.csv"
    fields = ["point_id", "kind", "aoi", "lon", "lat", "area_ha",
              "alarm_scenes", "r_bsi", "disturbance_class", "priority_reason",
              "status", "field_label", "field_note", "photo_required",
              "photo_path", "visit_date", "surveyor"]
    with field_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for index, item in enumerate(picked, 1):
            writer.writerow({
                "point_id": f"FIELD-POS-{index:02d}", "kind": "candidate_positive",
                "aoi": item["aoi"], "lon": f"{item['lon']:.7f}",
                "lat": f"{item['lat']:.7f}", "area_ha": item["area_ha"],
                "alarm_scenes": item["alarm_scenes"], "r_bsi": item["r_bsi"],
                "disturbance_class": item["class"],
                "priority_reason": "新批次高优先候选（alarm 景数×面积）",
                "status": "", "field_label": "", "field_note": "",
                "photo_required": "yes", "photo_path": "", "visit_date": "",
                "surveyor": "",
            })
        for item in negatives:
            writer.writerow({
                "point_id": item["id"], "kind": "unalerted_negative",
                "aoi": item["aoi"], "lon": f"{item['lon']:.7f}",
                "lat": f"{item['lat']:.7f}", "area_ha": "", "alarm_scenes": "",
                "r_bsi": "", "disturbance_class": "",
                "priority_reason": "未报警区随机对照（距候选≥1 km、距已知点≥2 km）",
                "status": "", "field_label": "", "field_note": "",
                "photo_required": "yes", "photo_path": "", "visit_date": "",
                "surveyor": "",
            })
    field_readme = SAMPLES / "README_外业30点执行说明.md"
    field_readme.write_text(f"""# 外业 30 点核查执行说明

清单：`{field_path.name}`（15 个高优先候选 + 15 个未报警随机对照）。

## 回填规则

- `field_label`：`illegal_mining` / `legal_mining` / `construction` /
  `natural` / `no_change` / `uncertain`。
- `status`：`verified` / `inaccessible` / `pending`。
- 每个点必须带经纬度水印照片，`photo_path` 填相对路径；到达不了写
  `inaccessible`，不得用街景或历史影像冒充现场。
- 回填后运行：
  `.venv\\Scripts\\python.exe scripts/yantai_model_gate.py --labels data/yantai_samples/verified_labels.csv --features data/yantai_samples/features_m1.csv`
  只有 `field_verified>=30` 和盲测通过才会晋级 M2。

> 负样本点用于验证“未报警区确实无采矿”，不是凑数；若现场发现采矿，
> 按真实结论填 `illegal_mining` 并升级核查。
""", encoding="utf-8")
    print(json.dumps({
        "second_review": {"n": len(selected), "by_stratum": {
            k: sum(1 for s in selected if s["stratum"] == k)
            for k in sorted(by_stratum)}},
        "field": {"path": str(field_path), "positives": len(picked),
                  "negatives": len(negatives)},
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())