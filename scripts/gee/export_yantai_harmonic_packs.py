"""GEE 谐波基线参数包批量导出（Python API）。

与 `export_yantai_harmonic_packs.js` 逐行对应，只是把 Code Editor 的
人工 Run 换成一次命令行提交：11 个 AOI（8 个业务区 + A_control 农田负对照
+ mining_belt 召回区 + penglai_core 内陆采石核心）× 2 个指数（BSI/NDVI）。

新版默认 5 项纯季节 + TALWAR 稳健回归 + n_obs 掩膜（9 波段），消除 b1 线性
外推；旧版 6 项 OLS 可用 `--trend linear` 复现，仅作 A/B 对照。

输出仍在 Google Drive，下载后放入 data/yantai_harmonic/，再执行：
  .venv\\Scripts\\python.exe scripts\\build_yantai_harmonic_baselines.py --verify-existing

前置条件（二选一）：
  1) 执行一次 `earthengine authenticate`，并在 .env 或环境变量设置 GEE_PROJECT；
  2) 配置服务账号：GEE_SERVICE_ACCOUNT + GEE_PRIVATE_KEY_FILE + GEE_PROJECT。

用法：
  # 只建图并校验（不建任务、不占配额）
  python scripts/gee/export_yantai_harmonic_packs.py --dry-run
  # 创建任务但不启动
  python scripts/gee/export_yantai_harmonic_packs.py --no-start
  # 启动全部 18 个任务并轮询到结束
  python scripts/gee/export_yantai_harmonic_packs.py --wait --poll 60
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.gee import gee_common  # noqa: E402

TWO_PI = 2.0 * math.pi
TERMS = ["b0", "b1", "cos1", "sin1", "cos2", "sin2"]
TERMS_SEASONAL = ["b0", "cos1", "sin1", "cos2", "sin2"]
SCALE_M = 20
CRS = "EPSG:32651"
TASK_LOG = ROOT / "data" / "yantai_harmonic" / "export_tasks.json"

# 11 个 AOI：7 个陆地矿区（含 mining_belt / wulonghe_hills）+ 3 条河道
# + A_control 农田负对照 + penglai_core 内陆采石核心。
# 与 export_yantai_harmonic_packs.js 保持一致；后两者仅评测使用。
AOIS = [
    {"id": "zhaoyuan", "bbox": [120.30, 37.25, 120.52, 37.45], "is_river": False},
    {"id": "laizhou", "bbox": [119.85, 37.10, 120.18, 37.30], "is_river": False},
    {"id": "mining_belt", "bbox": [120.15, 37.08, 120.36, 37.21], "is_river": False},
    {"id": "wulonghe_hills", "bbox": [120.58, 36.96, 120.76, 37.08], "is_river": False},
    {"id": "longkou", "bbox": [120.35, 37.55, 120.60, 37.75], "is_river": False},
    {"id": "penglai", "bbox": [120.65, 37.70, 120.90, 37.90], "is_river": False},
    {"id": "qixia", "bbox": [120.70, 37.20, 120.95, 37.40], "is_river": False},
    {"id": "jiehe", "bbox": [120.30, 37.35, 120.55, 37.55], "is_river": True},
    {"id": "wulonghe", "bbox": [120.55, 36.85, 120.85, 37.05], "is_river": True},
    {"id": "dagujiahe", "bbox": [121.10, 37.30, 121.35, 37.55], "is_river": True},
    {"id": "A_control", "bbox": [120.06, 37.40, 120.13, 37.47], "is_river": False},
    {"id": "penglai_core", "bbox": [120.72, 37.78, 120.80, 37.84], "is_river": False},
]


def predictors(ee, image, origin: str, trend: str = "zero"):
    """设计矩阵：零趋势 [1,cos1,sin1,cos2,sin2] 或线性 [1,t,...]。

    3 年短基线向 2025 外推 b1*t 会漂 0.1–0.2；默认零趋势（b1 槽位写 0），
    与本地 harmonic_baseline.predict(trend_mode="zero") 语义一致。
    """
    t = ee.Number(image.date().difference(ee.Date(origin), "day")).divide(365.25)
    angle = t.multiply(TWO_PI)
    terms = TERMS if trend == "linear" else TERMS_SEASONAL
    cols = [ee.Image.constant(1).toDouble()]
    if trend == "linear":
        cols.append(ee.Image.constant(t).toDouble())
    cols.extend([
        ee.Image.constant(angle.cos()).toDouble(),
        ee.Image.constant(angle.sin()).toDouble(),
        ee.Image.constant(angle.multiply(2).cos()).toDouble(),
        ee.Image.constant(angle.multiply(2).sin()).toDouble(),
    ])
    return ee.Image.cat(cols).rename(terms)


def mask_baseline(ee, image, is_river: bool):
    scl_list = [4, 5, 6, 7] if is_river else [4, 5, 7]
    scl_ok = ee.Image(0)
    for value in scl_list:
        scl_ok = scl_ok.Or(image.select("SCL").eq(value))
    clear = image.select("cs_cdf").gte(gee_common.THRESHOLDS["cloud_score_cdf"])
    return image.updateMask(clear.And(scl_ok))


def add_indices(ee, image):
    b = image.select(["B2", "B3", "B4", "B8", "B11", "B12"]).multiply(
        gee_common.SCALE)
    bsi = b.expression(
        "((B11 + B4) - (B8 + B2)) / ((B11 + B4) + (B8 + B2))",
        {"B2": b.select("B2"), "B4": b.select("B4"),
         "B8": b.select("B8"), "B11": b.select("B11")},
    ).rename("BSI")
    ndvi = b.expression(
        "(B8 - B4) / (B8 + B4)",
        {"B4": b.select("B4"), "B8": b.select("B8")},
    ).rename("NDVI")
    return image.addBands([bsi, ndvi])


def baseline_collection(ee, spec: dict, start: str, end: str):
    aoi = ee.Geometry.Rectangle(spec["bbox"])
    s2 = ee.ImageCollection(gee_common.COLLECTIONS["s2_sr_harmonized"]).filterBounds(
        aoi).filterDate(start, end)
    cs = ee.ImageCollection(gee_common.COLLECTIONS["cloud_score_plus"]).filterBounds(
        aoi).filterDate(start, end)
    return (s2.linkCollection(cs, ["cs_cdf"])
            .map(lambda img: add_indices(ee, mask_baseline(ee, img, spec["is_river"]))))


def fit_pack(ee, collection, band: str, origin: str,
             trend: str = "zero", min_obs: int = 18):
    """逐像元 K=2 稳健谐波回归；缺测像元保持 NaN，不补 0。

    默认 5 项纯季节（b1 槽位写 0）+ TALWAR 稳健回归；第 9 波段 n_obs
    记录基线有效观测数，少于 min_obs 的像元整包置 NaN。旧版 6 项 OLS
    可用 --trend linear 复现，仅作对照。
    """
    terms = TERMS if trend == "linear" else TERMS_SEASONAL
    stack = collection.map(
        lambda image: predictors(ee, image, origin, trend).addBands(
            image.select(band)))
    regression = stack.reduce(
        ee.Reducer.robustLinearRegression(numX=len(terms), numY=1))
    coef = regression.select("coefficients").arrayProject([0]).arrayFlatten([terms])
    if trend != "linear":
        # 保持 6 项波段布局，b1=0；本地 predict() 无需区分新旧包。
        coef = (coef.select(["b0"])
                .addBands(ee.Image.constant(0).rename("b1").toDouble())
                .addBands(coef.select(["cos1", "sin1", "cos2", "sin2"])))

    def predict(image):
        return predictors(ee, image, origin, "linear").multiply(coef).reduce(
            ee.Reducer.sum()).rename(band + "_hat")

    residuals = collection.map(
        lambda image: image.select(band).subtract(predict(image)).rename("residual"))
    resid_median = residuals.reduce(ee.Reducer.median()).rename("resid_median")
    resid_mad = residuals.map(
        lambda image: image.subtract(resid_median).abs().rename("resid_abs")
    ).reduce(ee.Reducer.median()).rename("resid_mad")
    n_obs = collection.select(band).count().rename("n_obs")
    enough = n_obs.gte(int(min_obs))
    # 9 波段顺序：[b0,b1,cos1,sin1,cos2,sin2,resid_median,resid_mad,n_obs]
    return (coef.updateMask(enough).addBands(resid_median.updateMask(enough))
            .addBands(resid_mad.updateMask(enough)).addBands(n_obs))


def _write_log(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "generated_at": date.today().isoformat(),
        "tasks": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="GEE 谐波基线参数包批量导出")
    parser.add_argument("--drive-folder", default="yantai_harmonic_20261204")
    parser.add_argument("--start", default="2022-01-01")
    parser.add_argument("--end", default="2024-12-31")
    parser.add_argument("--origin", default="2022-01-01")
    parser.add_argument("--scale", type=int, default=SCALE_M)
    parser.add_argument("--crs", default=CRS)
    parser.add_argument("--indexes", default="bsi,ndvi")
    parser.add_argument("--aois", default="", help="逗号分隔；默认全部 10 个（含评测区）")
    parser.add_argument("--trend", choices=["zero", "linear"], default="zero",
                        help="zero=5项纯季节稳健回归（默认）；linear=旧6项OLS对照")
    parser.add_argument("--min-obs", type=int, default=18,
                        help="基线有效观测数下限，低于此值整包置 NaN")
    parser.add_argument("--dry-run", action="store_true", help="只建图校验，不建任务")
    parser.add_argument("--no-start", action="store_true", help="创建任务但不启动")
    parser.add_argument("--wait", action="store_true", help="轮询任务状态直到结束")
    parser.add_argument("--poll", type=int, default=60, help="轮询间隔秒")
    parser.add_argument("--log", type=Path, default=TASK_LOG)
    args = parser.parse_args()

    indexes = [item.strip().lower() for item in args.indexes.split(",") if item.strip()]
    if any(item not in ("bsi", "ndvi") for item in indexes):
        raise SystemExit("--indexes 只接受 bsi,ndvi")

    wanted = [item.strip() for item in args.aois.split(",") if item.strip()]
    specs = [spec for spec in AOIS if not wanted or spec["id"] in wanted]
    if wanted and len(specs) != len(wanted):
        missing = sorted(set(wanted) - {spec["id"] for spec in specs})
        raise SystemExit(f"未知 AOI：{','.join(missing)}")

    ee = gee_common.ee_init()
    tasks: list[tuple[dict, str, object]] = []
    for spec in specs:
        collection = baseline_collection(ee, spec, args.start, args.end)
        region = ee.Geometry.Rectangle(spec["bbox"])
        for index in indexes:
            band = index.upper()
            pack = fit_pack(ee, collection, band, args.origin,
                            trend=args.trend, min_obs=args.min_obs).toFloat()
            description = f"harmonic_baseline_{spec['id']}_{index}"
            if args.dry_run:
                names = pack.bandNames().getInfo()
                print(f"[dry-run] {description}: bands={names} crs={args.crs} "
                      f"scale={args.scale}")
                continue
            task = ee.batch.Export.image.toDrive(
                image=pack,
                description=description,
                fileNamePrefix=description,
                folder=args.drive_folder,
                region=region,
                scale=args.scale,
                crs=args.crs,
                maxPixels=1e13,
                fileFormat="GeoTIFF",
            )
            started = not args.no_start
            if started:
                task.start()
            tasks.append((spec, index, task))
            print(f"[gee] {description}: task={task.id} started={started}")

    if args.dry_run:
        print(f"[dry-run] {len(specs) * len(indexes)} 个导出图校验通过，未提交任务。")
        return 0

    rows = []
    for spec, index, task in tasks:
        status = task.status()
        rows.append({
            "aoi": spec["id"],
            "index": index,
            "task_id": task.id,
            "description": task.config.get("description"),
            "state": status.get("state"),
            "error": status.get("error_message"),
        })
    _write_log(rows, args.log)
    print(f"[gee] 已登记 {len(rows)} 个任务 -> {args.log}")

    if args.wait:
        while True:
            pending = [task for _, _, task in tasks
                       if task.status().get("state") in ("READY", "RUNNING")]
            if not pending:
                break
            print(f"[gee] 等待 {len(pending)} 个任务……")
            time.sleep(max(args.poll, 10))
        rows = []
        failed = 0
        for spec, index, task in tasks:
            status = task.status()
            state = status.get("state")
            failed += 0 if state == "COMPLETED" else 1
            rows.append({
                "aoi": spec["id"], "index": index, "task_id": task.id,
                "description": task.config.get("description"),
                "state": state, "error": status.get("error_message"),
            })
        _write_log(rows, args.log)
        print(f"[gee] 结束：{len(rows) - failed} 完成 / {failed} 未完成。")
        if failed:
            return 1

    print("下载后放入 data/yantai_harmonic/，再运行："
          "python scripts/build_yantai_harmonic_baselines.py --verify-existing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())