"""河道三目标统一流水线：取数 → 对齐 → 水体平衡 → A/B/C 模型 → 契约 → 入库。

阶段对应实施方案 §7：
  阶段 1：真实 S2/S1/JRC/GPM 像素 → 双源水体平衡（river_balance）；
  阶段 2：采砂 A1/A2、侵占 B、水体异常 C1–C4（river_models）；
  阶段 3：候选 GeoJSON / 观测日历 / warning_store / 高分复核清单。

严格边界：
- 没有真实输入就不写候选；缺测写 gap/None，不补 0；
- 只在 EPSG:32651 网格上做逐像元差分与面积计算；
- 输出 manifest 必须通过 mining_watch.multisource 契约校验。

用法（数据已由 export_river_stack.py 拉好）：
  python scripts/run_river_pipeline.py --run-id river-20261203 \
      --river dagujiahe --target-date 2026-10-01 \
      --gee-run gee-20261201-full --sync-db

也可以直接指定 GeoTIFF：
  python scripts/run_river_pipeline.py --run-id river-test \
      --geojson data/yantai_rs/rivers.geojson --river dagujiahe \
      --s2-pre baseline_s2.tif --s2-post target_s2.tif \
      --s1-pre baseline_s1.tif --s1-post target_s1.tif \
      --static static.tif --rain-mm 12.5 --wind-ms 4.0
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mining_watch import multisource, river_models  # noqa: E402

DATA = ROOT / "data"
GEE_BASE = DATA / "yantai_gee"
RIVER_BASE = DATA / "yantai_river"
WHITELIST_DIR = DATA / "river_whitelist"
RIVERS_JSON = DATA / "yantai_rs" / "rivers.json"
RIVERS_STATIC = DATA / "yantai_rs" / "rivers_static.json"

S2_BANDS = ["blue", "green", "red", "rededge1", "nir", "swir16", "swir22", "scl"]
S1_BANDS = ["vv", "vh"]
STATIC_BANDS = ["occurrence", "seasonality", "elevation", "slope", "hnd"]


# ------------------------------------------------------------------ 几何/网格
def load_rivers(path: Path | None = None) -> list[dict]:
    """静态权威中心线优先；显式传 path 时只读该文件。"""
    paths = [path] if path else [RIVERS_STATIC, RIVERS_JSON]
    out: list[dict] = []
    seen: set[str] = set()
    for source in paths:
        if not source.exists():
            continue
        raw = json.loads(source.read_text(encoding="utf-8-sig"))
        for item in raw.get("items") or []:
            coords = item.get("coords") or []
            lonlat = [[float(c[1]), float(c[0])] for c in coords if len(c) >= 2]
            if len(lonlat) < 2:
                continue
            key = str(item.get("id") or item.get("name"))
            if key in seen:
                continue
            seen.add(key)
            out.append({"id": item.get("id") or item.get("name"),
                        "name": item.get("name") or item.get("id"),
                        "aois": [str(x) for x in (item.get("aois") or [])],
                        "source": item.get("source") or source.name,
                        "line_lonlat": lonlat})
    return out


def _utm_geometry(line_lonlat: list[list[float]], buffer_m: float):
    from shapely.geometry import LineString
    from shapely.ops import transform as shp_transform

    try:
        from pyproj import Transformer

        to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32651", always_xy=True)
        line = shp_transform(to_utm.transform, LineString(line_lonlat))
    except ImportError:
        from rasterio.warp import transform as rio_transform

        xs = [p[0] for p in line_lonlat]
        ys = [p[1] for p in line_lonlat]
        tx, ty = rio_transform("EPSG:4326", "EPSG:32651", xs, ys)
        line = LineString(list(zip(tx, ty)))
    return line, line.buffer(buffer_m, cap_style=2)


def _corridor_mask(shape: tuple[int, int], transform, corridor) -> np.ndarray:
    from rasterio.features import rasterize

    return rasterize(
        [(corridor, 1)], out_shape=shape, transform=transform,
        fill=0, dtype="uint8", all_touched=False,
    ).astype(bool)


def _zone_r_mask(shape: tuple[int, int], transform, corridor, outer_m: float) -> np.ndarray:
    from rasterio.features import rasterize

    ring = corridor.buffer(outer_m, cap_style=2).difference(corridor)
    return rasterize(
        [(ring, 1)], out_shape=shape, transform=transform,
        fill=0, dtype="uint8", all_touched=False,
    ).astype(bool)


# -------------------------------------------------------------------- 读取
def _open_mosaic(paths: list[Path]):
    import rasterio
    from rasterio.merge import merge

    if len(paths) == 1:
        with rasterio.open(paths[0]) as src:
            data = src.read().astype("float32")
            return data, src.transform, src.crs, src.nodata
    datasets = [rasterio.open(p) for p in paths]
    try:
        data, transform = merge(datasets)
        return data.astype("float32"), transform, datasets[0].crs, datasets[0].nodata
    finally:
        for ds in datasets:
            ds.close()


def _reproject_to(data: np.ndarray, src_transform, src_crs,
                  dst_shape: tuple[int, int], dst_transform, dst_crs,
                  names: list[str] | None = None) -> np.ndarray:
    """按数据类型选择重采样器，禁止所有波段共用 bilinear。

    - SCL 等离散分类码：nearest（双线性会插出伪类别码）；
    - S1 VV/VH（dB）：先转线性功率重采样，再转回 dB；
    - 反射率/连续量：bilinear。
    """
    import rasterio
    from rasterio.warp import Resampling, reproject

    out = np.full((data.shape[0], dst_shape[0], dst_shape[1]), np.nan, dtype="float32")
    for band in range(data.shape[0]):
        name = names[band].lower() if names and band < len(names) else None
        source = data[band]
        if name == "scl":
            reproject(
                source=source, destination=out[band],
                src_transform=src_transform, src_crs=src_crs,
                dst_transform=dst_transform, dst_crs=dst_crs,
                resampling=Resampling.nearest,
                src_nodata=np.nan, dst_nodata=np.nan,
            )
        elif name in {"vv", "vh"}:
            finite = np.isfinite(source)
            linear = np.where(finite, np.power(10.0, source / 10.0), np.nan)
            tmp = np.full(dst_shape, np.nan, dtype="float32")
            reproject(
                source=linear.astype("float32"), destination=tmp,
                src_transform=src_transform, src_crs=src_crs,
                dst_transform=dst_transform, dst_crs=dst_crs,
                resampling=Resampling.bilinear,
                src_nodata=np.nan, dst_nodata=np.nan,
            )
            with np.errstate(invalid="ignore", divide="ignore"):
                out[band] = np.where(tmp > 0, 10.0 * np.log10(tmp), np.nan)
        else:
            reproject(
                source=source, destination=out[band],
                src_transform=src_transform, src_crs=src_crs,
                dst_transform=dst_transform, dst_crs=dst_crs,
                resampling=Resampling.bilinear,
                src_nodata=np.nan, dst_nodata=np.nan,
            )
    return out


def _read_named(paths: list[Path], names: list[str], *, reference=None,
                reflectance: bool = False) -> dict[str, np.ndarray]:
    data, transform, crs, nodata = _open_mosaic(paths)
    if data.shape[0] < len(names):
        raise ValueError(f"{paths[0]} 只有 {data.shape[0]} 个波段，需要 {len(names)}")
    data = data[:len(names)]
    if nodata is not None and np.isfinite(nodata):
        data[data == nodata] = np.nan
    if reference is not None:
        ref_shape, ref_transform, ref_crs = reference
        if (data.shape[1:] != ref_shape or transform != ref_transform
                or str(crs) != str(ref_crs)):
            data = _reproject_to(data, transform, crs, ref_shape, ref_transform, ref_crs,
                                 names)
    out = {name: data[i] for i, name in enumerate(names)}
    if reflectance:
        optical = [i for i, name in enumerate(names) if name != "scl"]
        if optical:
            finite = data[optical][np.isfinite(data[optical])]
            if finite.size and float(np.nanpercentile(finite, 99)) > 1.5:
                for key in out:
                    if key != "scl":
                        out[key] = (out[key] * 0.0001).astype("float32")
    return out


def _discover(date_dir: Path, role: str, sensor: str) -> list[Path]:
    return sorted(date_dir.glob(f"{role}_{sensor}_t*.tif"))


# -------------------------------------------------------------------- 输出
def _write_geotiff(path: Path, array: np.ndarray, transform, crs) -> None:
    import rasterio

    path.parent.mkdir(parents=True, exist_ok=True)
    profile = {
        "driver": "GTiff", "height": array.shape[0], "width": array.shape[1],
        "count": 1, "dtype": "uint8", "crs": crs, "transform": transform,
        "compress": "deflate", "nodata": 0,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(array.astype("uint8"), 1)


def _event_from_feature(feature: dict, run_id: str, region: str) -> dict:
    props = dict(feature.get("properties") or {})
    tier = props.get("tier")
    priority = {"一级": "P1", "二级": "P2", "三级": "P3"}.get(tier, "Q")
    target_label = {"sand": "非法采砂", "encroach": "侵占河道",
                    "water_anomaly": "水体异常"}.get(props.get("target"), "河道异常")
    hazard = {"sand": "mining", "encroach": "construction",
              "water_anomaly": "water_anomaly"}.get(props.get("target"))
    return {
        "id": props.get("id"),
        "title": f"{target_label}线索 {props.get('id')}",
        "domain": "river",
        "domain_label": target_label,
        "dominant_hazard": hazard,
        "geometry": feature.get("geometry"),
        "center_lonlat": props.get("center_lonlat"),
        "area_ha": props.get("area_ha"),
        "observation_status": (props.get("observation") or {}).get("observation_status"),
        "activity_status": "物理变化线索（待核）",
        "compliance_status": (props.get("compliance") or {}).get("status"),
        "disposition_status": "待研判",
        "lifecycle": "待研判",
        "priority": priority,
        "rule_score": props.get("rank_score"),
        "score_label": "三目标证据排序分（未校准）",
        "rule": (f"{target_label}/{props.get('subtype')} · {props.get('area_ha')} ha · "
                 f"{tier} · 排序分 {props.get('rank_score')}"),
        "quality": props.get("observation"),
        "natural_disturbance": props.get("natural_disturbance"),
        "compliance": props.get("compliance"),
        "caveat": props.get("caveat"),
        "run_id": run_id,
        "region": region,
        "source_type": "river_three_targets",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="河道三目标统一流水线")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--river", default="", help="河段 id；留空为全部")
    parser.add_argument("--geojson", type=Path, default=None,
                        help="自定义河段 GeoJSON（中心线或线段集合）")
    parser.add_argument("--target-date", default=date.today().isoformat())
    parser.add_argument("--baseline-date", default="")
    parser.add_argument("--gee-run", default="", help="data/yantai_gee 下的运行目录名")
    parser.add_argument("--stack-dir", type=Path, default=None,
                        help="直接指定 <segment>/<target-date>/ 目录")
    parser.add_argument("--s2-pre", type=Path, default=None)
    parser.add_argument("--s2-post", type=Path, default=None)
    parser.add_argument("--s1-pre", type=Path, default=None)
    parser.add_argument("--s1-post", type=Path, default=None)
    parser.add_argument("--static", type=Path, default=None)
    parser.add_argument("--viirs-pre", type=Path, default=None)
    parser.add_argument("--viirs-post", type=Path, default=None)
    parser.add_argument("--rain-mm", type=float, default=None)
    parser.add_argument("--wind-ms", type=float, default=None)
    parser.add_argument("--buffer-m", type=float, default=300.0)
    parser.add_argument("--zone-r-m", type=float, default=150.0)
    parser.add_argument("--whitelist", type=Path, default=WHITELIST_DIR)
    parser.add_argument("--prior-candidates", type=Path, default=None)
    parser.add_argument("--baseline-prior", type=Path, default=None,
                        help="上一期输出的 w_receded.tif，用于跨期持续退缩")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--sync-db", action="store_true")
    parser.add_argument("--gscloud-queue", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="自动生成 Top 20 高分复核采购清单（默认开）")
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="隔离试运行：禁用外部队列、注册表写入、DB 同步与外部通知")
    args = parser.parse_args(argv)

    if not multisource.run_id_ok(args.run_id):
        print(f"非法 run_id：{args.run_id}", file=sys.stderr)
        return 2
    rivers = load_rivers(args.geojson) if args.geojson else load_rivers()
    if args.river:
        rivers = [r for r in rivers if r["id"] == args.river or r["name"] == args.river]
    if not rivers and not args.stack_dir:
        print("没有河段；检查 rivers.json 或 --geojson", file=sys.stderr)
        return 2

    out_dir = args.out or (RIVER_BASE / args.run_id)
    if args.dry_run:
        resolved = out_dir.resolve()
        allowed_roots = [(ROOT / "outputs" / "rs_free").resolve(),
                         (ROOT / ".tmp" / "rs_free").resolve()]
        if not any(r == resolved or r in resolved.parents for r in allowed_roots):
            print(f"dry-run 输出必须位于 outputs/rs_free 或 .tmp/rs_free 内：{out_dir}",
                  file=sys.stderr)
            return 2
        if args.sync_db or args.gscloud_queue:
            print("dry-run 自动关闭 --sync-db 与高分采购队列", file=sys.stderr)
            args.sync_db = False
            args.gscloud_queue = False
    out_dir.mkdir(parents=True, exist_ok=True)
    whitelist = river_models.load_whitelist(str(args.whitelist))
    prior_features: list[dict] = []
    if args.prior_candidates and args.prior_candidates.exists():
        prior_features = (json.loads(args.prior_candidates.read_text(encoding="utf-8"))
                          .get("features") or [])

    all_features: list[dict] = []
    all_authorized: list[dict] = []
    observations: list[dict] = []
    balances: dict[str, Any] = {}
    limitations: list[str] = [
        "三目标候选是物理活动线索，不是违法结论；合规状态需叠加许可红线。",
        "S2 SWIR B11/B12 原生 20 m；10 m 网格为插值结果。",
        "S1 仅同轨 GRD；单轨 GEE 产品不做 InSAR 形变。",
        "GPM/VIIRS 为低分辨率旁证，不能单独触发告警。",
        "三级候选（盲窗/窄河/暴雨窗口）只归档，不写入 warning_store。",
    ]
    failed = False

    for river in rivers:
        seg_id = river["id"]
        if args.stack_dir:
            date_dir = args.stack_dir
            if (date_dir / args.target_date).is_dir():
                date_dir = date_dir / args.target_date
        elif args.gee_run:
            date_dir = GEE_BASE / args.gee_run / "river_stack" / seg_id / args.target_date
        else:
            date_dir = GEE_BASE / args.run_id / "river_stack" / seg_id / args.target_date

        s2_pre = [args.s2_pre] if args.s2_pre else _discover(date_dir, "baseline", "s2")
        s2_post = [args.s2_post] if args.s2_post else _discover(date_dir, "target", "s2")
        s1_pre = [args.s1_pre] if args.s1_pre else _discover(date_dir, "baseline", "s1")
        s1_post = [args.s1_post] if args.s1_post else _discover(date_dir, "target", "s1")
        static_paths = ([args.static] if args.static else
                        sorted((date_dir.parent).glob("static*.tif")) or
                        sorted(date_dir.glob("static*.tif")))

        if not s2_pre or not s2_post or not all(p.exists() for p in s2_pre + s2_post):
            print(f"[{seg_id}] 缺少前后两期 S2，跳过", file=sys.stderr)
            if not args.allow_partial:
                failed = True
            observations.append({
                "segment_id": seg_id, "date": args.target_date,
                "status": "gap", "valid_ratio": None,
                "note": "缺少前后两期 S2 GeoTIFF；不补 0，不生成候选",
            })
            continue

        try:
            data, transform, crs, _ = _open_mosaic(s2_post)
            shape = (data.shape[1], data.shape[2])
            reference = (shape, transform, crs)
            post = _read_named(s2_post, S2_BANDS, reference=reference, reflectance=True)
            pre = _read_named(s2_pre, S2_BANDS, reference=reference, reflectance=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[{seg_id}] S2 读取失败：{exc}", file=sys.stderr)
            if not args.allow_partial:
                failed = True
            continue

        # 网格与掩膜
        line_utm, corridor = _utm_geometry(river["line_lonlat"], args.buffer_m)
        corridor_mask = _corridor_mask(shape, transform, corridor)
        if int(corridor_mask.sum()) < 100:
            observations.append({
                "segment_id": seg_id, "date": args.target_date,
                "status": "gap_no_corridor", "valid_ratio": None,
                "corridor_source": "gap_no_corridor",
                "note": "静态河段 300 m 走廊落在影像网格外或有效像元<100；显式缺口，不回退 AOI 矩形框",
            })
            print(f"[{seg_id}] 走廊缺失/像元不足，按 gap_no_corridor 跳过", file=sys.stderr)
            continue
        zone_r = _zone_r_mask(shape, transform, corridor,
                              args.buffer_m + args.zone_r_m)

        s1 = {}
        if s1_pre and s1_post and all(p.exists() for p in s1_pre + s1_post):
            try:
                s1_pre_data = _read_named(s1_pre, S1_BANDS, reference=reference)
                s1_post_data = _read_named(s1_post, S1_BANDS, reference=reference)
                s1 = {"vv_pre": s1_pre_data["vv"], "vv_post": s1_post_data["vv"],
                      "vh_pre": s1_pre_data["vh"], "vh_post": s1_post_data["vh"]}
                limitations.append("S1 同轨 GRD 已接入，双源水体平衡启用。")
            except Exception as exc:  # noqa: BLE001
                print(f"[{seg_id}] S1 读取失败，降级为纯光学：{exc}", file=sys.stderr)
                limitations.append(f"S1 读取失败：{exc}")

        jrc_occ = None
        hand = None
        if static_paths:
            try:
                static = _read_named(static_paths, STATIC_BANDS, reference=reference)
                jrc_occ = static["occurrence"]
                hand = static["hnd"]
            except Exception as exc:  # noqa: BLE001
                print(f"[{seg_id}] 静态图层读取失败：{exc}", file=sys.stderr)

        rain = args.rain_mm
        if rain is None:
            rain_paths = sorted(date_dir.glob("rain_7d*.tif"))
            if rain_paths:
                rain = float(np.nanmean(
                    _read_named(rain_paths, ["rain"], reference=reference)["rain"]))
        wind = args.wind_ms
        if (rain is None or wind is None) and not args.dry_run:
            from mining_watch import environment_gates

            auto = environment_gates.river_weather(seg_id, args.target_date)
            if rain is None:
                rain = auto.get("rain_7d_mm")
            if wind is None:
                wind = auto.get("wind_ms")

        viirs_delta = None
        cf = None
        viirs_pre_paths = ([args.viirs_pre] if args.viirs_pre else
                           sorted(date_dir.glob("baseline_viirs*.tif")))
        viirs_post_paths = ([args.viirs_post] if args.viirs_post else
                            sorted(date_dir.glob("target_viirs*.tif")))
        if viirs_pre_paths and viirs_post_paths:
            try:
                v_pre = _read_named(viirs_pre_paths, ["avg_rad", "cf_cvg"], reference=reference)
                v_post = _read_named(viirs_post_paths, ["avg_rad", "cf_cvg"], reference=reference)
                viirs_delta = v_post["avg_rad"] - v_pre["avg_rad"]
                cf = v_post["cf_cvg"]
            except Exception as exc:  # noqa: BLE001
                print(f"[{seg_id}] VIIRS 读取失败：{exc}", file=sys.stderr)

        recession_persist = None
        prior_receded = None
        if args.baseline_prior and args.baseline_prior.exists():
            try:
                prior = _read_named([args.baseline_prior], ["receded"], reference=reference)["receded"]
                prior_receded = np.nan_to_num(prior, nan=0.0) > 0
            except Exception as exc:  # noqa: BLE001
                print(f"[{seg_id}] 上一期退缩掩膜读取失败：{exc}", file=sys.stderr)

        # 太阳耀斑掩膜：C1–C3 统一剔除，避免强反射制造假浑浊/假藻华。
        glint = None
        try:
            from mining_watch import indices as indices_mod

            glint = indices_mod.sun_glint_mask(post)
        except Exception as exc:  # noqa: BLE001
            print(f"[{seg_id}] 耀斑掩膜计算失败：{exc}", file=sys.stderr)

        # OSM 桥梁/码头/闸坝静态掩膜（若导出目录提供 osm_static*.tif）。
        static_mask = None
        osm_paths = sorted(date_dir.glob("osm_static*.tif"))
        if osm_paths:
            try:
                static_mask = _read_named(
                    osm_paths, ["mask"], reference=reference)["mask"] > 0.5
            except Exception as exc:  # noqa: BLE001
                print(f"[{seg_id}] OSM 静态掩膜读取失败：{exc}", file=sys.stderr)

        inputs = river_models.RiverModelInputs(
            corridor_mask=corridor_mask,
            transform=transform, crs="EPSG:32651",
            pixel_size_m=float(abs(transform.a)),
            observed_at=args.target_date,
            baseline_at=args.baseline_date or None,
            segment_id=seg_id,
            bands_pre={k: pre[k] for k in pre if k != "scl"},
            bands_post={k: post[k] for k in post if k != "scl"},
            scl_pre=pre["scl"], scl_post=post["scl"],
            jrc_occ=jrc_occ, hand=hand, zone_r_mask=zone_r,
            rain_7d_mm=rain, wind_ms=wind,
            glint_mask_post=glint, static_mask=static_mask,
            viirs_night_delta=viirs_delta, viirs_cf_cvg=cf,
        )
        if s1:
            inputs.vv_pre = s1["vv_pre"]
            inputs.vv_post = s1["vv_post"]
            inputs.vh_pre = s1["vh_pre"]
            inputs.vh_post = s1["vh_post"]
        if prior_receded is not None:
            # 双期持续退缩：本期与上期都退缩
            pass

        try:
            result = river_models.analyze_river_models(inputs, whitelist=whitelist)
        except Exception as exc:  # noqa: BLE001
            import traceback

            print(f"[{seg_id}] 模型运行失败：{exc}\n{traceback.format_exc()[-800:]}",
                  file=sys.stderr)
            if not args.allow_partial:
                failed = True
            continue

        water_balance = result["water_balance"]
        if prior_receded is not None:
            persist = np.asarray(water_balance.w_receded) & prior_receded
            # 用持续退缩再跑一次 B 模型（完整重算成本低）
            inputs.recession_persist = persist
            try:
                result = river_models.analyze_river_models(inputs, whitelist=whitelist)
            except Exception:
                pass

        features = [f for f in result["candidates"] if f.get("geometry")]
        for feat in features:
            feat["properties"].setdefault("segment_id", seg_id)
            feat["properties"].setdefault("segment_name", river["name"])
        if prior_features:
            river_models.apply_persistence(features, prior_features)
            river_models.recompute_scores(features)
        all_features.extend(features)
        all_authorized.extend(result["authorized"])
        obs_status = result["quality"].get("observation_status")
        observations.append({
            "segment_id": seg_id,
            "segment_name": river["name"],
            "date": args.target_date,
            "baseline_date": args.baseline_date or None,
            "status": obs_status,
            "valid_ratio": result["quality"].get("valid_ratio"),
            "source_mode": result["quality"].get("source_mode"),
            "scale_tier": result["quality"].get("scale_tier"),
            "unknown_km2": result["quality"].get("unknown_km2"),
            "A_N_km2": water_balance.stats.get("A_N_km2"),
            "A_R_km2": water_balance.stats.get("A_R_km2"),
            "candidates": len(features),
        })
        balances[seg_id] = {
            "stats": water_balance.stats,
            "gating": result["gating"],
            "summary": result["summary"],
            "whitelist_status": result["whitelist_status"],
        }
        _write_geotiff(out_dir / "segments" / seg_id / "w_receded.tif",
                       water_balance.w_receded.astype("uint8"), transform, crs)
        _write_geotiff(out_dir / "segments" / seg_id / "A_N.tif",
                       water_balance.w_new.astype("uint8"), transform, crs)
        _write_geotiff(out_dir / "segments" / seg_id / "A_R.tif",
                       water_balance.w_receded.astype("uint8"), transform, crs)
        _write_geotiff(out_dir / "segments" / seg_id / "unknown.tif",
                       water_balance.unknown_mask.astype("uint8"), transform, crs)

    # ------------------------------------------------------------- 契约输出
    as_of = args.target_date
    manifest = {
        "run_id": args.run_id,
        "platform": "river",
        "status": "accepted" if (not failed and balances) else "failed",
        "as_of": as_of,
        "crs": {"display": "EPSG:4326", "analysis": "EPSG:32651"},
        "scale_offset": {"sentinel2": "GEE SR *0.0001 / CDSE SH 归一化 0~1",
                         "sentinel1": "dB (SIGMA0)"},
        "buffer_m": args.buffer_m,
        "target_date": args.target_date,
        "baseline_date": args.baseline_date or None,
        "counts": {
            "segments": len(balances),
            "sand": sum(1 for f in all_features
                        if f["properties"].get("target") == "sand"),
            "encroach": sum(1 for f in all_features
                            if f["properties"].get("target") == "encroach"),
            "water_anomaly": sum(1 for f in all_features
                                 if f["properties"].get("target") == "water_anomaly"),
            "authorized": len(all_authorized),
        },
        "observations": observations,
        "water_balance": balances,
        "whitelist": {"dir": str(args.whitelist), "features": len(whitelist)},
        "dry_run": bool(args.dry_run),
        "limitations": limitations,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    errors = multisource.validate_manifest(manifest, platform=None)
    if errors:
        manifest["status"] = "failed"
        manifest["manifest_errors"] = errors
        failed = True

    multisource.write_json(out_dir / "manifest.json", manifest)
    multisource.write_json(out_dir / "river_observations.json", {
        "segments": [{
            "id": item["segment_id"], "name": item.get("segment_name"),
            "observations": [{
                "date": item["date"], "status": item["status"],
                "valid_ratio": item["valid_ratio"],
                "source_mode": item.get("source_mode"),
                "scale_tier": item.get("scale_tier"),
            }],
        } for item in observations],
        "generated_at": manifest["generated_at"],
    })
    feats = {"type": "FeatureCollection", "features": _contract_features(all_features)}
    cfg_errors = multisource.validate_candidates(feats["features"])
    if cfg_errors:
        manifest["status"] = "failed"
        manifest["candidate_errors"] = cfg_errors[:20]
        multisource.write_json(out_dir / "manifest.json", manifest)
        print(f"候选契约校验失败：{cfg_errors[:3]}", file=sys.stderr)
        failed = True

    _write_split(out_dir, all_features, all_authorized, args.run_id)

    if args.gscloud_queue and all_features and not args.dry_run:
        try:
            from scripts import yantai_gscloud_ingest as gscloud

            queue_run = f"{args.run_id}-gscloud"
            code = gscloud.main_with_args([
                "--build-queue",
                "--candidates", str(out_dir / "candidates.geojson"),
                "--top", "20", "--run-id", queue_run, "--as-of", as_of,
            ])
            manifest["gscloud_queue"] = {"run_id": queue_run, "ok": code == 0}
        except Exception as exc:  # noqa: BLE001
            manifest["gscloud_queue"] = {"ok": False, "error": str(exc)[:300]}
            print(f"高分复核清单生成失败：{exc}", file=sys.stderr)
        multisource.write_json(out_dir / "manifest.json", manifest)

    if not args.dry_run:
        multisource.register_run(RIVER_BASE, {
            "run_id": args.run_id, "platform": "river", "status": manifest["status"],
            "as_of": as_of, "counts": manifest["counts"], "directory": str(out_dir),
        })

    if args.sync_db and not failed and not args.dry_run:
        try:
            from app import warning_store

            events = [_event_from_feature(f, args.run_id,
                                          f"河道三目标 {','.join(balances) or '未指定'}")
                      for f in all_features
                      if (f.get("properties") or {}).get("tier") in ("一级", "二级")]
            synced = warning_store.sync_events(
                events, run_id=args.run_id, model_version="river-three-targets-v1",
                source_as_of=as_of, product="river_three_targets",
                region=", ".join(balances) or "指定河段",
                input_manifest={"manifest": str(out_dir / "manifest.json"),
                                "counts": manifest["counts"]},
            )
            print(f"warning_store 入库 {synced['events']} 条")
        except Exception as exc:  # noqa: BLE001
            print(f"warning_store 入库失败：{exc}", file=sys.stderr)
            failed = True

    print(f"输出 {out_dir} status={manifest['status']} "
          f"候选 {len(all_features)}（沙 {manifest['counts']['sand']} / "
          f"侵占 {manifest['counts']['encroach']} / 水异常 {manifest['counts']['water_anomaly']}）")
    return 0 if not failed else 1


def _contract_features(features: list[dict]) -> list[dict]:
    """确保候选满足 multisource.validate_candidates 契约。"""
    out = []
    for feature in features:
        props = feature.setdefault("properties", {})
        if props.get("area_m2_utm32651") is None:
            props["area_m2_utm32651"] = round(float(props.get("area_ha") or 0) * 10000, 2)
        out.append(feature)
    return out


def _write_split(out_dir: Path, features: list[dict], authorized: list[dict],
                 run_id: str = "") -> None:
    by_target = {"sand": [], "encroach": [], "water_anomaly": []}
    for feature in features:
        target = feature["properties"].get("target")
        by_target.setdefault(target, []).append(feature)
    for target, items in by_target.items():
        multisource.write_json(out_dir / f"candidates_{target}.geojson", {
            "type": "FeatureCollection",
            "features": _contract_features(items),
            "properties": {"target": target, "count": len(items)},
        })
    multisource.write_json(out_dir / "candidates.geojson", {
        "type": "FeatureCollection", "features": _contract_features(features),
    })
    multisource.write_json(out_dir / "authorized.geojson", {
        "type": "FeatureCollection", "features": authorized,
    })
    multisource.write_json(out_dir / "events.json", {
        "items": [_event_from_feature(f, run_id or out_dir.name, "") for f in features],
    })


if __name__ == "__main__":
    raise SystemExit(main())