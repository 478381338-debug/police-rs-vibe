"""疑似采石扩边检测（公开 Sentinel-2 本地缓存版）。

与 `scripts/yantai_mining_activity_annual.py` 的区别：
  - 逐景 SCL 逐像元掩膜，水体/云影不再污染指标；
  - 相对 2024 基线逐期（真实成像日）判断，不再猜月份；
  - 同像元双期独立确认（间隔 ≥15 天、图斑有效率 ≥70%），并加上 90 天确认
    窗口与恢复重置，跨年孤立扰动不再拼凑成持续变化；
  - 采石语境按边界邻接/最近距离判定，允许向林草地推进的真实扩边；
  - 全阶段漏斗计数 + 可解释连续细排分（rank_score_continuous）；
  - 连通域保留全部多部件与内环孔洞，落库像元面积与投影面积做一致性校验；
  - 稳定地点身份由 `site_tracks.assign_tracks()` 维护，event_id 仅作快照号。

输出事件已经是“可发布疑似线索”，但合规状态一律保持“许可待核”。
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from rasterio.features import shapes as raster_shapes
from rasterio.warp import Resampling, reproject, transform as warp_transform
from rasterio.warp import transform_bounds
from scipy import ndimage
from shapely.geometry import Polygon
from shapely.geometry import shape as shp_shape
from shapely.ops import transform as shp_transform
from shapely.ops import unary_union

from . import open_s2_cache as osc


MODEL_VERSION = "yantai-open-quarry-v4"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return default


def _pack_mask(mask: np.ndarray) -> str:
    """T1：布尔掩膜压缩成可传输字符串（zlib+base64，长度显式记录）。"""
    import base64
    import zlib

    packed = np.packbits(np.asarray(mask, dtype=np.uint8).ravel(order="C"))
    return base64.b64encode(zlib.compress(packed.tobytes(), 6)).decode("ascii")


def _unpack_mask(text: str, shape: tuple[int, int]) -> np.ndarray:
    import base64
    import zlib

    raw = zlib.decompress(base64.b64decode(text.encode("ascii")))
    bits = np.unpackbits(np.frombuffer(raw, dtype=np.uint8))
    return bits[: shape[0] * shape[1]].reshape(shape).astype(bool)


def _persistent_state(observations: list[tuple[str, np.ndarray]],
                      min_span_days: int,
                      max_window_days: int | None = None,
                      recovery_limit: int = 2,
                      valid_masks: list[np.ndarray] | None = None) -> dict:
    """状态机明细：确认并集、首次确认日、最后活跃日与当前活跃状态。"""
    first_alarm = observations[0][1]
    confirmed = np.zeros_like(first_alarm, dtype=bool)
    first_confirm = np.zeros_like(first_alarm, dtype=np.int32)
    last_active = np.zeros_like(first_alarm, dtype=np.int32)
    active = np.zeros_like(confirmed)
    # B3：保留完整命中窗口。旧的 last_hit/prior_hit 只记最近两次命中，
    # 连续命中 0/5/10/15 时第 15 天的候选配对证据被自己覆盖，导致漏判。
    # eligible 保存“已满确认间隔”的最近命中日；pending 保存尚未满间隔的
    # 逐日命中掩膜，按日推进时整体转入 eligible，等价于保留全部可配对日。
    eligible = np.zeros_like(first_alarm, dtype=np.int32)
    recover = np.zeros_like(first_alarm, dtype=np.int16)
    pending: list[tuple[int, np.ndarray]] = []
    span = max(1, int(min_span_days))
    window = int(max_window_days) if max_window_days is not None else None
    order = sorted(range(len(observations)), key=lambda i: observations[i][0])
    for index in order:
        date, alarm = observations[index]
        valid = (valid_masks[index] if valid_masks is not None
                 else np.ones_like(alarm, dtype=bool))
        day = datetime.fromisoformat(date).toordinal()
        hit = np.asarray(alarm, dtype=bool) & valid
        miss = valid & ~hit
        # 关闭期次后重新命中：清空未决历史，重开一期。
        restart = hit & (~active | (recover >= recovery_limit))
        # 两次未命中关闭后清空历史，避免旧锚点跨期参与配对。
        closed_before = (recover >= recovery_limit) & ~active
        reset_px = closed_before | restart
        if reset_px.any():
            eligible[reset_px] = 0
            # 旧期次未满间隔的命中同样作废，否则会跨期配对。
            for _, h_mask in pending:
                h_mask[reset_px] = False
        # 满确认间隔的命中转入 eligible（取该像元最近一次满龄命中）。
        keep: list[tuple[int, np.ndarray]] = []
        for h_day, h_mask in pending:
            if h_day <= day - span:
                eligible = np.where(h_mask, np.maximum(eligible, h_day), eligible)
            else:
                keep.append((h_day, h_mask))
        pending = keep
        if window is not None:
            eligible = np.where((eligible > 0) & (day - eligible > window),
                                0, eligible)
        # 先判当前景：用“当前之前”的命中做配对，再把当前命中纳入历史。
        pair = (eligible > 0) & ((day - eligible) >= span)
        ok_now = hit & pair
        confirmed |= ok_now
        first_confirm = np.where(ok_now & (first_confirm == 0), day, first_confirm)
        last_active = np.where(hit, day, last_active)
        active |= hit
        recover[hit] = 0
        recover = np.where(miss, recover + 1, recover).astype(np.int16)
        closed = miss & active & (recover >= recovery_limit)
        active &= ~closed
        eligible[closed] = 0
        if hit.any():
            pending.append((day, hit.copy()))
    return {"confirmed": confirmed, "first_confirm": first_confirm,
            "last_active": last_active, "active": active, "recover": recover}


def _persistent_mask(observations: list[tuple[str, np.ndarray]],
                     min_span_days: int,
                     max_window_days: int | None = None,
                     recovery_limit: int = 2,
                     valid_masks: list[np.ndarray] | None = None,
                     return_first_confirm: bool = False
                     ) -> np.ndarray | tuple[np.ndarray, np.ndarray]:
    """同像元三态滑动状态机：命中 → 待复核 → 恢复重置。

    旧实现只判 `day - first_day >= 15`，会把 2025 年 5 月与 2026 年 8 月的两次
    孤立扰动拼成“持续变化”。这里补三条约束：

    - **窗口上限**：确认只认 `[t-W, t]` 内首末命中间隔 `<= W` 天；持续活跃时
      锚点随滚动窗口前移（不是丢弃），仍能确认长期扩边；
    - **恢复重置**：连续 `recovery_limit` 次有效观测回落到正常背景即关闭本期，
      下一次命中重新开期；云遮挡（无效观测）不触发重置；
    - **有效观测判定**：只有 `valid` 像元参与命中与恢复，避免“没看见”被当恢复。

    B3 修正（2026-12-13）：只保留最近两次命中仍会漏判——命中日 0、5、10、15
    时第 15 天的配对证据 `0` 已被后两次命中挤出历史。现按日推进保留完整命中
    窗口：满 `span` 天的命中进入 `eligible`，当前命中 t 只要
    `eligible ∈ [t-W, t-span]`（边界含等号）即确认。日期按成像日排序，
    `valid_masks` 缺省视为全有效。

    `observations` 为 `(date, alarm_mask)`；`valid_masks` 同名顺序，缺省视为全有效。
    返回“任一期次内被确认过”的像元并集；`return_first_confirm=True` 时
    另返回首次满足确认的日期（ordinal，0=未确认）。
    """
    state = _persistent_state(observations, min_span_days, max_window_days,
                              recovery_limit, valid_masks)
    if return_first_confirm:
        return state["confirmed"], state["first_confirm"]
    return state["confirmed"]


@dataclass
class Settings:
    baseline_years: tuple[int, ...] = (2022, 2023, 2024)
    monitor_years: tuple[int, ...] = (2025, 2026)
    albedo_min: float = 0.22
    ndvi_max: float = 0.20
    core_buffer_m: float = 300.0
    min_area_ha: float = 0.5
    slope_min_deg: float = 5.0
    tpi_min_abs: float = 1.2
    min_valid_ratio: float = 0.70
    confirm_span_days: int = 15
    # 确认窗口上限：同像元首末命中必须落在 90 天滚动窗内；跨年孤立扰动不拼凑。
    max_confirm_window_days: int = 90
    # 连续 N 次有效观测回到背景即关闭本期变化（恢复重置）。
    recovery_observations: int = 2
    d_albedo_strip: float = 0.04
    d_ndvi_strip: float = -0.05
    d_albedo_bare: float = 0.06
    d_bsi_bare: float = 0.04
    water_freq_max: float = 0.5
    mndwi_max: float = 0.0
    pixel_m: float = 20.0
    cropland_min_dates: int = 3
    cropland_min_area_ha: float = 1.0
    max_events: int = 200
    core_min_years: int = 2
    # 发布下限：低于 2 ha 的亮斑多为场院/道路/小坑，留作候选不入预警台账。
    # 方案 §4.3 评估结论：降到 0.5 ha 可多覆盖 8/14 已核正样本，代价 2/16 难负；
    # 默认仍 2.0，需要时用 YANTAI_OPEN_WATCH_MIN_PUBLISH_HA=0.5 试跑。
    min_publish_area_ha: float = field(
        default_factory=lambda: _env_float("YANTAI_OPEN_WATCH_MIN_PUBLISH_HA", 2.0))
    # 采石语境判据：新斑块边缘与历史矿面邻接（扩边 1–2 px 命中比）或最近距离。
    # 不再用“斑块内 WorldCover 裸地占比”，否则向林草地推进的真实扩边会被误杀。
    edge_adj_min_frac: float = 0.15
    core_max_dist_m: float = 60.0
    # 滚动矿面核心：把监测期连续两年仍为裸面的采面并入核心，支持持续扩边跟踪。
    rolling_core: bool = True

    def to_dict(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v)
                for k, v in self.__dict__.items()}


@dataclass
class Detector:
    cache_dir: Path
    settings: Settings = field(default_factory=Settings)
    dem_path: Path | None = None
    worldcover_paths: list[Path] = field(default_factory=list)
    as_of: str | None = None

    def __post_init__(self) -> None:
        self.cache_dir = Path(self.cache_dir)
        root = Path(__file__).resolve().parents[1]
        if self.dem_path is None:
            candidate = root / "data" / "yantai_layers" / "static_merged" / \
                "dem_slope_tpi_utm32651.tif"
            self.dem_path = candidate if candidate.is_file() else None
        if not self.worldcover_paths:
            lc_dir = root / "data" / "landcover"
            self.worldcover_paths = sorted(lc_dir.glob("ESA_WorldCover*_N3*E12*_Map.tif"))
        self.manifest = osc.load_manifest(self.cache_dir)
        if not self.manifest.get("scenes"):
            raise SystemExit(f"{self.cache_dir} 缓存为空，先跑 yantai_fetch_open_s2.py")
        self.transform = self._transform()
        self.shape = self._shape()

    # ------------------------------------------------------------- 基础栅格
    def _transform(self):
        from affine import Affine
        import rasterio

        first = self.manifest["scenes"][0]
        with rasterio.open(self.cache_dir / first["chip"]) as src:
            return src.transform

    def _shape(self) -> tuple[int, int]:
        import rasterio

        first = self.manifest["scenes"][0]
        with rasterio.open(self.cache_dir / first["chip"]) as src:
            return int(src.height), int(src.width)

    def _terrain(self) -> tuple[np.ndarray, np.ndarray]:
        H, W = self.shape
        slope = np.full((H, W), np.nan, dtype="float32")
        tpi = np.full((H, W), np.nan, dtype="float32")
        if not self.dem_path or not Path(self.dem_path).is_file():
            return slope, tpi
        import rasterio
        from rasterio.windows import from_bounds

        x0, y0 = self.transform * (0, 0)
        x1, y1 = self.transform * (W, H)
        with rasterio.open(self.dem_path) as src:
            left, right = max(x0, src.bounds.left), min(x1, src.bounds.right)
            bottom, top = max(y1, src.bounds.bottom), min(y0, src.bounds.top)
            if right <= left or top <= bottom:
                return slope, tpi
            window = from_bounds(left, bottom, right, top, src.transform)
            data = src.read([1, 2], window=window)
            win_transform = src.window_transform(window)
        for band, dest in ((0, slope), (1, tpi)):
            reproject(source=data[band], destination=dest,
                      src_transform=win_transform, src_crs="EPSG:32651",
                      dst_transform=self.transform, dst_crs="EPSG:32651",
                      src_nodata=np.nan, dst_nodata=np.nan,
                      resampling=Resampling.bilinear)
        return slope, tpi

    def _worldcover(self) -> np.ndarray:
        """WorldCover 2021 分类码对齐到分析网格；无数据处 0。"""
        H, W = self.shape
        codes = np.zeros((H, W), dtype="uint8")
        if not self.worldcover_paths:
            return codes
        import rasterio
        from rasterio.windows import from_bounds

        x0, y0 = self.transform * (0, 0)
        x1, y1 = self.transform * (W, H)
        for path in self.worldcover_paths:
            with rasterio.open(path) as src:
                left, bottom, right, top = transform_bounds(
                    "EPSG:32651", src.crs, x0, y1, x1, y0, densify_pts=21)
                left, right = max(left, src.bounds.left), min(right, src.bounds.right)
                bottom, top = max(bottom, src.bounds.bottom), min(top, src.bounds.top)
                if right <= left or top <= bottom:
                    continue
                window = from_bounds(left, bottom, right, top, src.transform)
                data = src.read(1, window=window)
                win_transform = src.window_transform(window)
                dst = np.zeros((H, W), dtype="uint8")
                reproject(source=data, destination=dst,
                          src_transform=win_transform, src_crs=src.crs,
                          dst_transform=self.transform, dst_crs="EPSG:32651",
                          src_nodata=0, dst_nodata=0,
                          resampling=Resampling.nearest)
                codes = np.where(dst > 0, dst, codes)
        return codes

    # --------------------------------------------------------------- 基线
    def usable_scenes(self) -> tuple[list[dict], dict]:
        """按 as_of 截断场景清单；日期非法或截止后才有的景不入当日回测。"""
        from datetime import date as _date

        scenes = list(self.manifest.get("scenes") or [])
        invalid: list[str] = []
        future = 0
        out: list[dict] = []
        for scene in scenes:
            raw = str(scene.get("date") or "")[:10]
            try:
                _date.fromisoformat(raw)
            except ValueError:
                invalid.append(str(scene.get("scene_id") or raw))
                continue
            if self.as_of and raw > str(self.as_of)[:10]:
                future += 1
                continue
            out.append(scene)
        status = {
            "as_of": self.as_of,
            "input_scenes": len(scenes),
            "used_scenes": len(out),
            "excluded_future": future,
            "excluded_invalid_date": len(invalid),
            "invalid_scene_ids": invalid[:10],
        }
        return out, status

    def baseline(self, observations: list[dict]) -> dict[str, Any] | None:
        s = self.settings
        years = [y for y in s.baseline_years
                 if any(int(ob["scene"].get("year") or 0) == y for ob in observations)]
        if not years:
            # B1：截止前没有基线 → 明确返回缺失，不生成“无变化”。
            return None
        comps = {y: osc.annual_composite(observations, y) for y in years}
        names = ("albedo", "ndvi", "bsi", "mndwi")
        base = {name: np.nanmedian(np.stack([comps[y][name] for y in years]), axis=0)
                for name in names}
        base["water_freq"] = np.nanmax(np.stack([comps[y]["water_freq"] for y in years]),
                                       axis=0)
        base["valid_obs_count"] = np.nansum(
            np.stack([comps[y]["valid_obs_count"] for y in years]), axis=0)
        bare_years = np.zeros(self.shape, dtype="int16")
        for y in years:
            c = comps[y]
            with np.errstate(all="ignore"):
                quarry = ((c["albedo"] >= s.albedo_min)
                          & (c["ndvi"] <= s.ndvi_max)
                          & ~(c["water_freq"] >= s.water_freq_max)
                          & np.isfinite(c["albedo"]))
            bare_years += quarry.astype("int16")
        base["bare_years"] = bare_years
        base["core"] = bare_years >= s.core_min_years
        base["quarry_2024"] = None
        if 2024 in comps:
            c = comps[2024]
            with np.errstate(all="ignore"):
                base["quarry_2024"] = ((c["albedo"] >= s.albedo_min)
                                       & (c["ndvi"] <= s.ndvi_max)
                                       & np.isfinite(c["albedo"]))
        else:
            base["quarry_2024"] = np.zeros(self.shape, dtype=bool)
        base["years"] = years
        base["composites"] = comps
        base["last_date"] = max(
            (ob["scene"]["date"] for ob in observations
             if int(ob["scene"].get("year") or 0) in years), default=None)
        base["rolling_years"] = []
        return base

    def _consecutive_bare(self, composites: list[dict]) -> np.ndarray:
        """连续裸面年数：只有相邻年份都裸才算持续，避免隔年拼凑。"""
        s = self.settings
        run = np.zeros(self.shape, dtype="int16")
        best = np.zeros(self.shape, dtype="int16")
        for comp in composites:
            with np.errstate(all="ignore"):
                bare = ((comp["albedo"] >= s.albedo_min)
                        & (comp["ndvi"] <= s.ndvi_max)
                        & ~(comp["water_freq"] >= s.water_freq_max)
                        & np.isfinite(comp["albedo"]))
            run = np.where(bare, run + 1, 0).astype("int16")
            best = np.maximum(best, run)
        return best

    def rolling_core_at(self, observations: list[dict], base: dict,
                        date_t: str) -> dict[str, Any]:
        """日期 t 的适用矿面：只用 t 之前完整结束的年度 + 已可用观测。

        B1：旧实现用整段监测期（含未来年份）的年度合成算滚动核心，2025 年
        的回测会看到 2026 年的采面。这里按观测日推进：
        - 早于 t 的完整监测年度，用该年全部观测；
        - t 所在年度只取日期严格早于 t 的观测（当前景不参与自己的邻接依据）；
        - 只有相邻年份连续裸面 >= core_min_years 才并为核心。
        """
        s = self.settings
        year_t = int(str(date_t)[:4])
        monitor_years = sorted({int(ob["scene"].get("year") or 0)
                                for ob in observations
                                if int(ob["scene"].get("year") or 0) in s.monitor_years
                                and int(ob["scene"].get("year") or 0) <= year_t})
        comps: list[dict] = []
        years: list[int] = []
        sources: list[str] = []
        for year in monitor_years:
            subset = observations
            if year == year_t:
                subset = [ob for ob in observations
                          if str(ob["scene"].get("date") or "")[:10] < str(date_t)[:10]]
            if not any(int(ob["scene"].get("year") or 0) == year for ob in subset):
                continue
            comps.append(osc.annual_composite(subset, year))
            years.append(year)
            sources.extend(ob["scene"]["scene_id"] for ob in subset
                           if int(ob["scene"].get("year") or 0) == year)
        core = np.asarray(base["core"], dtype=bool).copy()
        rolling_years: list[int] = []
        if s.rolling_core and len(comps) >= 1:
            consecutive = self._consecutive_bare(comps)
            if len(years) >= s.core_min_years:
                core |= consecutive >= s.core_min_years
                rolling_years = years
        version = hashlib.sha256(
            np.packbits(core).tobytes() + str(date_t).encode()).hexdigest()[:16]
        return {"core": core, "rolling_years": rolling_years,
                "core_version": version, "source_scene_ids": sorted(set(sources))}

    # --------------------------------------------------------------- 检测
    def date_candidates(self, obs: dict, base: dict[str, Any],
                        near_core: np.ndarray,
                        base_date: dict[str, Any] | None = None) -> dict[str, Any]:
        s = self.settings
        valid = obs["valid"]
        ref = base_date or base
        d_alb = obs["albedo"] - ref["albedo"]
        d_ndvi = obs["ndvi"] - ref["ndvi"]
        d_bsi = obs["bsi"] - ref["bsi"]
        with np.errstate(all="ignore"):
            quarry_now = ((obs["albedo"] >= s.albedo_min)
                          & (obs["ndvi"] <= s.ndvi_max)
                          & (np.nan_to_num(obs["mndwi"], nan=9.0) <= s.mndwi_max)
                          & ~obs["water"] & valid)
            strip = (quarry_now & (d_alb >= s.d_albedo_strip)
                     & (d_ndvi <= s.d_ndvi_strip))
            bare = (quarry_now & (d_alb >= s.d_albedo_bare)
                    & (d_bsi >= s.d_bsi_bare)
                    & (np.nan_to_num(ref["ndvi"], nan=-1.0) >= 0.0))
            mask = (strip | bare) & ~base["quarry_2024"] & near_core
            mask &= np.nan_to_num(base["water_freq"], nan=0.0) < s.water_freq_max
        mask = np.nan_to_num(mask, nan=False).astype(bool)
        return {
            "mask": mask,
            "strip": np.nan_to_num(strip, nan=False).astype(bool),
            "bare": np.nan_to_num(bare, nan=False).astype(bool),
            "valid_ratio": float(valid.mean()),
            "date": obs["scene"]["date"],
            "scene_ids": obs.get("scene_ids") or [obs["scene"]["scene_id"]],
            "valid": valid,
            "obs": obs,
        }

    def _doy_baseline(self, observations: list[dict], date_str: str,
                      min_obs: int = 3, base: dict[str, Any] | None = None
                      ) -> dict[str, Any] | None:
        """按物候对齐的同日窗基线：取基线年 ±30 天内所有有效观测的中位。

        直接用全年中位对比单期观测会让春季/秋季物候差异冒充“植被剥离”，
        因此每个监测成像日优先用同季节基线；样本不足才回落全年基线。

        B2 修正：同季中位逐像元要求四项指数共同有效日期数 >= `min_obs`；
        不足的像元明确回退全年基线并记录原因，全年仍不足则标“不可判”
        （NaN + unjudgeable_mask），不用单期值或 0 填充。
        """
        from datetime import date as _date

        try:
            target = _date.fromisoformat(str(date_str)[:10])
        except ValueError:
            return None
        target_doy = target.timetuple().tm_yday
        years = set(self.settings.baseline_years)
        picked = []
        picked_days: list[int] = []
        for ob in observations:
            if int(ob["scene"].get("year") or 0) not in years:
                continue
            try:
                day = _date.fromisoformat(
                    str(ob["scene"].get("date"))[:10])
            except ValueError:
                continue
            doy = day.timetuple().tm_yday
            diff = abs(doy - target_doy)
            if diff <= 30 or diff >= 335:
                picked.append(ob)
                picked_days.append(doy)
        names = ("albedo", "ndvi", "bsi", "mndwi")
        shape = np.asarray(observations[0]["albedo"]).shape
        common = np.zeros(shape, dtype="int16")
        if picked:
            for ob in picked:
                ok = np.asarray(ob["valid"], dtype=bool)
                for name in names:
                    ok = ok & np.isfinite(np.asarray(ob[name]))
                common += ok.astype("int16")
        have = len(picked) >= int(min_obs)
        if have:
            same = {name: np.nanmedian(np.stack([ob[name] for ob in picked]), axis=0)
                    for name in names}
        else:
            same = {name: np.full(shape, np.nan, dtype="float32") for name in names}
        fallback = common < int(min_obs)
        annual_count = np.asarray(
            (base or {}).get("valid_obs_count", np.zeros(shape)), dtype="int16")
        annual = {name: (np.asarray(base[name], dtype="float32")
                         if base and base.get(name) is not None
                         else np.full(shape, np.nan, dtype="float32"))
                  for name in names}
        unjudgeable = fallback & (annual_count < int(min_obs))
        merged = {}
        for name in names:
            use_same = ~fallback
            merged[name] = np.where(use_same, same[name], annual[name])
            merged[name] = np.where(unjudgeable, np.nan, merged[name])
        gaps = sorted(set(picked_days))
        max_gap = max((b - a for a, b in zip(gaps, gaps[1:])), default=0)
        reasons = []
        if not have:
            reasons.append("same_season_obs_insufficient")
        if bool(fallback.any()):
            reasons.append("pixel_common_valid_below_min_obs")
        if bool(unjudgeable.any()):
            reasons.append("annual_baseline_insufficient")
        return {
            **merged,
            "obs_count": len(picked),
            "common_valid_count": common,
            "valid_ratio": (common.astype("float32") / max(len(picked), 1)),
            "fallback_mask": fallback,
            "unjudgeable_mask": unjudgeable,
            "max_gap_days": int(max_gap),
            "min_obs": int(min_obs),
            "reason": ",".join(reasons) or None,
        }

    def daily_states(self) -> dict[str, Any]:
        """检测器与坐标探针共用的按日输入（B1 单一事实源）。

        返回 `obs_all`、固定基线、以及每个监测日的候选/有效掩膜/适用矿面
        版本与来源场景。末端邻接、分数与摘要都从这里取，不再各自用全期
        核心回填。
        """
        s = self.settings
        scenes, scene_status = self.usable_scenes()
        obs_all = osc.daily_observations(self.cache_dir, scenes)
        if self.as_of:
            cutoff = str(self.as_of)[:10]
            obs_all = [ob for ob in obs_all
                       if str(ob["scene"].get("date") or "")[:10] <= cutoff]
        base = self.baseline(obs_all) if obs_all else None
        state: dict[str, Any] = {
            "obs_all": obs_all,
            "base": base,
            "scene_status": scene_status,
            "days": [],
            "status": "ok",
            "reasons": [],
        }
        if base is None:
            state["status"] = "no_baseline_before_cutoff"
            state["reasons"].append("截止前无基线年观测")
            return state
        monitor = [ob for ob in obs_all
                   if int(ob["scene"].get("year") or 0) in s.monitor_years]
        if not monitor:
            state["status"] = "no_monitor_observations"
            state["reasons"].append("截止前无监测期有效观测")
            return state
        buffer_px = max(1, int(round(s.core_buffer_m / s.pixel_m)))
        year_cache: dict[int, dict] = {}

        def _composite_year(observations: list[dict], year: int) -> dict:
            # 完整结束的年度只算一次；当前年按“日期 < t”另算，不入缓存。
            if year not in year_cache:
                year_cache[year] = osc.annual_composite(observations, year)
            return year_cache[year]

        for ob in sorted(monitor, key=lambda o: str(o["scene"].get("date") or "")):
            date_t = str(ob["scene"].get("date") or "")[:10]
            year_t = int(date_t[:4])
            rolling_years = sorted({int(o["scene"].get("year") or 0)
                                    for o in obs_all
                                    if int(o["scene"].get("year") or 0) in s.monitor_years
                                    and int(o["scene"].get("year") or 0) < year_t})
            comps = [_composite_year(obs_all, y) for y in rolling_years]
            sources = [o["scene"]["scene_id"] for o in obs_all
                       if int(o["scene"].get("year") or 0) in rolling_years]
            partial = [o for o in obs_all
                       if int(o["scene"].get("year") or 0) == year_t
                       and str(o["scene"].get("date") or "")[:10] < date_t]
            if partial:
                comps.append(osc.annual_composite(partial, year_t))
                rolling_years = rolling_years + [year_t]
                sources.extend(o["scene"]["scene_id"] for o in partial)
            core = np.asarray(base["core"], dtype=bool).copy()
            if s.rolling_core and comps and len(rolling_years) >= s.core_min_years:
                core |= self._consecutive_bare(comps) >= s.core_min_years
            near_core = ndimage.binary_dilation(core, iterations=buffer_px)
            version = hashlib.sha256(np.packbits(core).tobytes()).hexdigest()[:16]
            doy = self._doy_baseline(obs_all, date_t, base=base)
            cand = self.date_candidates(ob, base, near_core, doy)
            state["days"].append({
                "date": date_t,
                "candidate": cand,
                "valid": cand["valid"],
                "core": core,
                "core_version": version,
                "rolling_years": rolling_years,
                "core_source_scene_ids": sorted(set(sources)),
                "doy_baseline_obs": (doy or {}).get("obs_count"),
                "doy_fallback_pixels": int(((doy or {}).get("fallback_mask")
                                            if doy is not None else np.zeros(0)).sum())
                if doy is not None else 0,
                "doy_unjudgeable_pixels": int(((doy or {}).get("unjudgeable_mask")
                                               if doy is not None else np.zeros(0)).sum())
                if doy is not None else 0,
            })
        return state

    def detect(self) -> dict[str, Any]:
        s = self.settings
        state = self.daily_states()
        obs_all = state["obs_all"]
        base = state["base"]
        if state["status"] != "ok":
            summary = {
                "generated_at": datetime.now(timezone.utc).astimezone()
                .isoformat(timespec="seconds"),
                "aoi": self.manifest.get("aoi"),
                "model_version": MODEL_VERSION,
                "cache_dir": str(self.cache_dir),
                "settings": s.to_dict(),
                "as_of": self.as_of,
                "data_status": state["status"],
                "data_status_reasons": state["reasons"],
                "scene_status": state["scene_status"],
                "baseline_years": [],
                "baseline_last_date": None,
                "rolling_core_years": [],
                "observations": len(obs_all),
                "monitor_observations": 0,
                "observed_through": None,
                "candidates_raw": 0,
                "persistent_candidate_pixels": 0,
                "events": 0,
                "funnel": {"raw_candidate_pixels": 0,
                           "persistent_candidate_pixels": 0, "components": 0,
                           "blocked": {}, "events": 0},
                "excluded": [],
            }
            return {"events": [], "excluded": [], "summary": summary,
                    "baseline": base or {}, "candidates": [], "mask_labels": None,
                    "masks": {}, "meta": {}, "observations": [],
                    "core_by_date": {}, "rolling_years_by_date": {}}
        days = state["days"]
        candidates = [day["candidate"] for day in days]
        monitor = [ob for ob in obs_all
                   if int(ob["scene"].get("year") or 0) in s.monitor_years]
        union = np.zeros(self.shape, dtype=bool)
        for cand in candidates:
            union |= cand["mask"]
        persistent = _persistent_mask(
            [(c["date"], c["mask"]) for c in candidates],
            s.confirm_span_days, s.max_confirm_window_days,
            s.recovery_observations,
            valid_masks=[c["valid"] for c in candidates])
        labels, count = ndimage.label(persistent, structure=np.ones((3, 3)))
        slope, tpi = self._terrain()
        worldcover = self._worldcover()
        min_px = int(np.ceil(s.min_area_ha * 10000 / (s.pixel_m ** 2)))
        funnel = {
            "raw_candidate_pixels": int(union.sum()),
            "persistent_candidate_pixels": int(persistent.sum()),
            "components": int(count),
            "blocked": {},
            "events": 0,
        }

        def _block(stage: str, reason: str, record: dict | None = None) -> None:
            funnel["blocked"][stage] = funnel["blocked"].get(stage, 0) + 1
            if record is not None:
                record["blocked_stage"] = stage
                record["blocked_reason"] = reason

        core_by_date = {day["date"]: day["core"] for day in days}
        core_version_by_date = {day["date"]: day["core_version"] for day in days}
        core_cache: dict[str, tuple[np.ndarray, np.ndarray]] = {}

        def _core_geometry(date_t: str) -> tuple[np.ndarray, np.ndarray]:
            # 首次确认时点的适用矿面：只在需要时做距离变换。
            if date_t not in core_cache:
                core = core_by_date.get(date_t)
                if core is None:
                    core = np.asarray(base["core"], dtype=bool)
                core_cache[date_t] = (
                    ndimage.binary_dilation(core, iterations=2),
                    ndimage.distance_transform_edt(~core))
            return core_cache[date_t]

        events: list[dict] = []
        excluded: list[dict] = []
        small_candidates: list[dict] = []
        for label in range(1, count + 1):
            comp = labels == label
            area_px = int(comp.sum())
            if area_px < min_px:
                _block("min_area", "below_min_area")
                continue
            cover: list[dict] = []
            for cand in candidates:
                inside = float(cand["valid"][comp].mean())
                share = float(cand["mask"][comp].mean())
                if inside >= s.min_valid_ratio and share >= 0.15:
                    cover.append({**cand, "valid_ratio": inside})
            if len(cover) < 2:
                _block("cover", "insufficient_independent_dates")
                continue
            dates = sorted(c["date"] for c in cover)
            # B3：连通块复核用完整有效日序列（含零命中日），恢复记录不被
            # “命中占比 >=15%”预筛掉；云遮挡日仍不参与恢复。
            support_seq = [c for c in candidates
                           if float(c["valid"][comp].mean()) >= s.min_valid_ratio]
            pstate = _persistent_state(
                [(c["date"], c["mask"]) for c in support_seq],
                s.confirm_span_days, s.max_confirm_window_days,
                s.recovery_observations,
                valid_masks=[c["valid"] for c in support_seq])
            confirmed_px = pstate["confirmed"]
            first_confirm_px = pstate["first_confirm"]
            if int(confirmed_px[comp].sum()) < min_px:
                _block("support", "insufficient_repeated_pixels")
                continue

            # B3：成斑确认日必须逐日复核——只用当日及此前已确认像元，
            # 当日连通块面积达门槛且有效比例合格，首个全部通过的日期才算确认日。
            # 不能用终态轮廓倒推，也不能取最早单像元日。
            def _day_component_check(cand: dict) -> tuple[bool, int, int]:
                day_ord = datetime.fromisoformat(
                    str(cand["date"])[:10]).toordinal()
                asof = comp & (first_confirm_px > 0) & (first_confirm_px <= day_ord)
                if int(asof.sum()) < min_px:
                    return False, int(asof.sum()), 0
                lab, n_lab = ndimage.label(asof, structure=np.ones((3, 3)))
                best = 0
                for lab_i in range(1, n_lab + 1):
                    part = lab == lab_i
                    px = int(part.sum())
                    if px < min_px or px <= best:
                        continue
                    if float(cand["valid"][part].mean()) < s.min_valid_ratio:
                        continue
                    best = px
                return best >= min_px, int(asof.sum()), best

            confirm_date = None
            confirm_evidence: list[dict] = []
            for cand in support_seq:
                passed, n_conf, biggest = _day_component_check(cand)
                confirm_evidence.append({
                    "date": str(cand["date"]),
                    "confirmed_pixels": n_conf,
                    "max_component_pixels": biggest,
                    "passed": bool(passed),
                })
                if passed:
                    confirm_date = str(cand["date"])
                    break
            if not confirm_date:
                _block("support", "no_day_reaches_area_threshold")
                continue
            geom_utm = self._vectorize(comp)
            if geom_utm.is_empty:
                _block("geometry", "empty_geometry")
                continue
            wc_bare_frac = float(np.mean(worldcover[comp] == 60)) if comp.any() else 0.0
            mean_slope = _mean(slope[comp])
            mean_tpi = _mean(np.abs(tpi[comp]))
            wc_counts = worldcover[comp].astype("int64")
            wc_main = int(np.bincount(wc_counts).argmax()) if wc_counts.size else 0
            area_vec = float(geom_utm.area)
            area_px_ha = area_px * (s.pixel_m ** 2) / 10000.0
            area_vec_ha = area_vec / 10000.0
            rel = abs(area_vec_ha - area_px_ha) / max(area_px_ha, 1e-9)
            water_flag = (wc_main == 80
                          or (np.nan_to_num(base["ndvi"][comp], nan=1.0).mean() < 0
                              and np.nan_to_num(base["mndwi"][comp], nan=0.0).mean() > 0))
            terrain_unknown = mean_slope is None and mean_tpi is None
            last_active = max(c["date"] for c in cover)
            valid_dates = [c["date"] for c in support_seq]
            latest_valid = valid_dates[-1] if valid_dates else None
            unseen = None
            for cand in candidates:
                if str(cand["date"]) >= str(confirm_date):
                    break
                inside = float(cand["valid"][comp].mean())
                share = float(cand["mask"][comp].mean())
                if inside >= s.min_valid_ratio and share < 0.15:
                    unseen = str(cand["date"])
            core_dilate, core_dist_px = _core_geometry(confirm_date)
            latest_candidate = str(candidates[-1]["date"]) if candidates else None
            observation_gap = bool(latest_valid and latest_candidate
                                   and str(latest_valid) < latest_candidate)
            active_any = bool(pstate["active"][comp].any())
            recover_max = int(np.max(pstate["recover"][comp])) if comp.any() else 0
            confirmed_any = bool(confirmed_px[comp].any())

            # T3：图斑层有效回落计数。逐日看整个图斑在该日是否仍有变化面；
            # 一次有效未中 → recovery_pending，连续两次 → inactive。
            # 局部零散未中不否定仍在满足标准的持续支撑。
            valid_miss_run = 0
            support_day = None
            for cand in reversed(support_seq):
                share = float(cand["mask"][comp].mean())
                if share >= 0.15:
                    support_day = str(cand["date"])
                    break
                valid_miss_run += 1

            # T3：扩边 = 首次确认轮廓之外、超出一像元误差带的新增像元持续存在。
            def _confirmed_asof(day_text: str | None):
                if not day_text:
                    return None
                day_ord = datetime.fromisoformat(str(day_text)[:10]).toordinal()
                mask_t = comp & (first_confirm_px > 0) & (first_confirm_px <= day_ord)
                return self._vectorize(mask_t) if mask_t.any() else None

            expanding = False
            if active_any:
                base_geom = _confirmed_asof(confirm_date)
                latest_geom = _confirmed_asof(latest_valid)
                if (base_geom is not None and latest_geom is not None
                        and not base_geom.is_empty and not latest_geom.is_empty):
                    extra = latest_geom.difference(base_geom.buffer(s.pixel_m))
                    expanding = extra.area > (s.pixel_m ** 2)
            if observation_gap:
                temporal_state = "observation_gap"
                state_reason = "最后一期图斑有效覆盖不足，保持上次可靠状态"
            elif expanding:
                temporal_state = "expanding"
                state_reason = "首次确认轮廓外出现超误差带的持续新增"
            elif valid_miss_run == 0 and active_any:
                temporal_state = "active"
                state_reason = "当日有效观测仍满足持续变化判据"
            elif valid_miss_run == 1:
                temporal_state = "recovery_pending"
                state_reason = "出现一次有效回落，暂不关闭本期"
            elif valid_miss_run >= 2 and confirmed_any:
                temporal_state = "inactive"
                state_reason = "连续两次有效回落关闭本期，仅表示变化信号结束"
            else:
                temporal_state = "pending"
                state_reason = "已有命中但尚未满足双期确认"
            boundary = comp & ~ndimage.binary_erosion(comp)
            boundary_px = max(int(boundary.sum()), 1)
            edge_adj = float((boundary & core_dilate).sum()) / boundary_px
            core_dist_m = float(core_dist_px[comp].min()) * s.pixel_m
            record = {
                "mask": comp,
                "geom_utm": geom_utm,
                "cover": cover,
                "first_alarm_date": dates[0],
                "confirmed_date": confirm_date,
                "last_active_date": last_active,
                "latest_valid_obs_date": latest_valid,
                "last_attempt_date": latest_candidate,
                "last_unseen_date": unseen,
                "temporal_state": temporal_state,
                "state_reason": state_reason,
                "observation_gap": observation_gap,
                "valid_miss_run": valid_miss_run,
                "support_date": support_day or last_active,
                "confirm_evidence": confirm_evidence,
                "confirm_count": len(cover),
                "first_scene_ids": cover[0]["scene_ids"],
                "confirm_scene_ids": (
                    next((c["scene_ids"] for c in candidates
                          if c["date"] == confirm_date), None)
                    or cover[-1]["scene_ids"]),
                "area_px_ha": round(area_px_ha, 4),
                "area_vec_ha": round(area_vec_ha, 4),
                "area_m2_utm32651": round(area_vec, 1),
                "area_rel_error": rel,
                "slope_deg": mean_slope,
                "tpi_abs_m": mean_tpi,
                "terrain_unknown": terrain_unknown,
                "worldcover": wc_main,
                "worldcover_bare_frac": round(wc_bare_frac, 4),
                "edge_adjacency": round(edge_adj, 4),
                "core_min_dist_m": round(core_dist_m, 1),
                "water_fluctuation": water_flag,
                "core_version": core_version_by_date.get(confirm_date),
            }
            # B5：几何一致性、反证检查与连续细排分先于发布面积分流计算，
            # 小斑块也带完整证据分量，供独立候选集与诊断抽检使用。
            record.update(self._continuous_rank(record, base))
            if wc_main == 80 or water_flag:
                _block("water", "water_fluctuation_excluded", record)
                excluded.append(record)
                continue
            if wc_main == 40:
                # 耕地翻耕/收割同样会“亮化+NDVI 下降”，不作为采石扩边发布；
                # 单列审查记录，必要时人工复核。
                _block("landcover", "cropland_excluded", record)
                excluded.append(record)
                continue
            if wc_main == 50:
                _block("landcover", "built_up_excluded", record)
                excluded.append(record)
                continue
            if not terrain_unknown:
                if (mean_slope or 0.0) < s.slope_min_deg and \
                        (mean_tpi or 0.0) < s.tpi_min_abs:
                    _block("terrain", "terrain_flat", record)
                    excluded.append(record)
                    continue
            if edge_adj < s.edge_adj_min_frac and \
                    core_dist_m > s.core_max_dist_m:
                # 采石语境改判边界邻接/最近距离：向林草地推进的剥离面保留，
                # 远离矿面且孤立的平坦亮斑才降为审查记录（方案 §2.2）。
                _block("context", "low_quarry_context", record)
                excluded.append(record)
                continue
            if rel >= 0.005:
                _block("area_check", "area_inconsistent", record)
                excluded.append(record)
                continue
            if area_px_ha < s.min_publish_area_ha:
                _block("publish_area", "below_publish_area", record)
                record["candidate_pool"] = "small_candidate"
                if 0.5 <= area_px_ha < s.min_publish_area_ha:
                    record["candidate_id"] = _candidate_id(
                        self.manifest.get("aoi"), geom_utm, dates[0], confirm_date)
                    record["missing_flags"] = {
                        "terrain_unknown": bool(terrain_unknown),
                        "valid_ratio_missing": False,
                        "worldcover_missing": wc_main == 0,
                    }
                    small_candidates.append(record)
                excluded.append(record)
                continue
            record["last_unseen_date"] = unseen or base["last_date"]
            events.append(record)
        funnel["events"] = len(events)
        funnel["excluded_total"] = len(excluded)
        funnel["small_candidates"] = len(small_candidates)
        funnel["events_pre_dedupe"] = len(events)
        events = self._dedupe(events)
        funnel["spatial_merged"] = funnel["events_pre_dedupe"] - len(events)
        small_sorted = sorted(
            {str(r["candidate_id"]): r for r in small_candidates}.values(),
            key=lambda r: (-float(r.get("rank_score_continuous") or 0.0),
                           -float(r["area_px_ha"]), str(r["candidate_id"])))
        for rank, record in enumerate(small_sorted, start=1):
            record["selection_rank_score"] = rank
        area_sorted = sorted(
            small_sorted,
            key=lambda r: (-float(r["area_px_ha"]),
                           -float(r.get("rank_score_continuous") or 0.0),
                           str(r["candidate_id"])))
        for rank, record in enumerate(area_sorted, start=1):
            record["selection_rank_area"] = rank
        # 队列改用连续细排分（同分回退面积），不再按面积倒序排队。
        events.sort(key=lambda r: (-float(r.get("rank_score_continuous") or 0.0),
                                   -r["area_px_ha"]))
        out_events = []
        masks: dict[str, np.ndarray] = {}
        meta: dict[str, dict] = {}
        used_ids: dict[str, int] = {}
        for rank, record in enumerate(events[:s.max_events], start=1):
            feature = self._finalize(record, base, rank)
            event_id = feature["properties"]["event_id"]
            used_ids[event_id] = used_ids.get(event_id, 0) + 1
            if used_ids[event_id] > 1:
                event_id = f"{event_id}-{used_ids[event_id]}"
                feature["properties"]["event_id"] = event_id
            masks[event_id] = record["mask"]
            meta[event_id] = {"cover": record["cover"],
                              "confirm_evidence": record.get("confirm_evidence")}
            out_events.append(feature)
        funnel["truncated_max_events"] = len(events) - len(out_events)
        funnel["published"] = len(out_events)
        summary = {
            "generated_at": datetime.now(timezone.utc).astimezone()
            .isoformat(timespec="seconds"),
            "aoi": self.manifest.get("aoi"),
            "model_version": MODEL_VERSION,
            "cache_dir": str(self.cache_dir),
            "settings": s.to_dict(),
            "as_of": self.as_of,
            "data_status": "ok",
            "scene_status": state["scene_status"],
            "baseline_years": base["years"],
            "baseline_last_date": base["last_date"],
            "rolling_core_years": sorted({y for day in days
                                          for y in day.get("rolling_years") or []}),
            "core_versions": {day["date"]: day["core_version"] for day in days},
            "core_years_by_date": {day["date"]: day.get("rolling_years") or []
                                   for day in days},
            "core_missing_dates": [day["date"] for day in days
                                   if day.get("core_version") is None],
            "doy_baseline": {
                day["date"]: {
                    "obs_count": day.get("doy_baseline_obs"),
                    "fallback_pixels": day.get("doy_fallback_pixels"),
                    "unjudgeable_pixels": day.get("doy_unjudgeable_pixels"),
                } for day in days},
            "observations": len(obs_all),
            "monitor_observations": len(monitor),
            "observed_through": max((str(ob["scene"].get("date"))
                                     for ob in monitor), default=None),
            "candidates_raw": int(union.sum()),
            "persistent_candidate_pixels": int(persistent.sum()),
            "events": len(out_events),
            "small_candidates": len(small_sorted),
            "funnel": funnel,
            "excluded": [{k: r.get(k) for k in (
                              "exclusion_reason", "blocked_stage", "blocked_reason",
                              "area_px_ha", "area_vec_ha",
                              "area_m2_utm32651", "area_rel_error",
                              "edge_adjacency", "core_min_dist_m",
                              "first_alarm_date", "confirmed_date",
                              "confirm_count", "worldcover", "worldcover_bare_frac",
                              "slope_deg", "tpi_abs_m")}
                         | {"terrain_unknown": bool(r.get("terrain_unknown")),
                            "water_fluctuation": bool(r.get("water_fluctuation"))}
                         for r in excluded],
        }
        slim_obs = [{"scene": ob["scene"], "valid": ob["valid"],
                     "scene_ids": ob.get("scene_ids")
                     or [ob["scene"]["scene_id"]]} for ob in obs_all]
        # T1：逐日有效区/变化面与逐事件掩膜索引，供构包计算共同有效区。
        event_meta = {str(ev["properties"]["event_id"]): ev["properties"]
                      for ev in out_events}
        mask_index = {
            "version": "yt-mask-index-v1",
            "aoi": self.manifest.get("aoi"),
            "crs": "EPSG:32651",
            "pixel_m": s.pixel_m,
            "transform": list(self.transform)[:6],
            "width": int(self.shape[1]),
            "height": int(self.shape[0]),
            "baseline_last_date": base.get("last_date"),
            "model_version": MODEL_VERSION,
            "days": [
                {"date": day["date"],
                 "scene_ids": day["candidate"].get("scene_ids") or [],
                 "core_version": day.get("core_version"),
                 "valid_pixels": int(day["valid"].sum()),
                 "denominator": int(day["valid"].size),
                 "candidate_pixels": int(day["candidate"]["mask"].sum()),
                 "valid": _pack_mask(day["valid"]),
                 "candidate": _pack_mask(day["candidate"]["mask"])}
                for day in days
            ],
            "events": {},
        }
        day_by_date = {day["date"]: day for day in days}
        for event_id, mask in masks.items():
            event_props = event_meta.get(str(event_id)) or {}
            latest = event_props.get("latest_valid_obs_date")
            day = day_by_date.get(str(latest))
            # Q 取最新有效日的当日变化面（与图斑相交），不是历史确认并集。
            qmask = mask & day["candidate"]["mask"] if day else mask
            mask_index["events"][str(event_id)] = {
                "confirmed_date": event_props.get("confirmed_date"),
                "latest_valid_obs_date": latest,
                "mask": _pack_mask(qmask),
            }
        return {"events": out_events, "excluded": excluded,
                "summary": summary, "baseline": base,
                "candidates": candidates, "mask_labels": labels,
                "masks": masks, "meta": meta, "observations": slim_obs,
                "days": days, "small_candidates": small_sorted,
                "mask_index": mask_index,
                "core_by_date": {day["date"]: day["core"] for day in days}}

    # ------------------------------------------------------------- 排序与探针
    def _last_unseen(self, candidates: list[dict], comp: np.ndarray,
                     first_date: str) -> str | None:
        """首报前最近一次“图斑有效且未报警”的成像日（变化区间左端点）。"""
        last = None
        for cand in sorted(candidates, key=lambda c: c["date"]):
            if str(cand["date"]) >= first_date:
                break
            inside = float(cand["valid"][comp].mean()) if comp.any() else 0.0
            share = float(cand["mask"][comp].mean()) if comp.any() else 0.0
            if inside >= self.settings.min_valid_ratio and share < 0.15:
                last = str(cand["date"])
        return last

    def _continuous_rank(self, record: dict, base: dict) -> dict:
        """无高分常态期的可解释连续细排分（0–100，不是违法概率）。

        四个互不重复的证据组：时序强度、空间地形、多源表征、显式反证。
        缺测组写 null 并从分母剔除（不补 0），覆盖度如实标注。
        """
        s = self.settings
        cover = record.get("cover") or []
        first = cover[0] if cover else None
        last = cover[-1] if cover else None
        comp = record["mask"]

        def _clip(value: float) -> float:
            return max(0.0, min(1.0, float(value)))

        span_days = 0
        if first and last:
            try:
                span_days = (datetime.fromisoformat(last["date"])
                             - datetime.fromisoformat(first["date"])).days
            except ValueError:
                span_days = 0
        d_albedo = 0.0
        d_ndvi = 0.0
        if last:
            alb = _mean(last["obs"]["albedo"][comp])
            ndvi = _mean(last["obs"]["ndvi"][comp])
            if alb is not None and _mean(base["albedo"][comp]) is not None:
                d_albedo = alb - _mean(base["albedo"][comp])
            if ndvi is not None and _mean(base["ndvi"][comp]) is not None:
                d_ndvi = ndvi - _mean(base["ndvi"][comp])
        temporal = (
            0.30 * _clip(record["confirm_count"] / 4.0)
            + 0.25 * _clip(span_days / 90.0)
            + 0.25 * _clip((d_albedo / 0.10 + (-d_ndvi) / 0.10) / 2.0)
            + 0.20 * _clip(record["area_px_ha"] / 5.0)
        )
        perimeter = record["geom_utm"].length or 1.0
        compact = 4 * np.pi * record["geom_utm"].area / (perimeter ** 2)
        terrain = 0.5 if record.get("terrain_unknown") else min(
            1.0, ((record.get("slope_deg") or 0.0) / 20.0
                  + (record.get("tpi_abs_m") or 0.0) / 10.0) / 2.0)
        spatial = (
            0.45 * _clip(record.get("edge_adjacency") or 0.0)
            + 0.25 * (1.0 - _clip((record.get("core_min_dist_m") or 0.0) / 300.0))
            + 0.15 * _clip(compact)
            + 0.15 * terrain
        )
        # 本通道没有逐图斑 L2/L3/L4 特征时按缺测处理，权重重新归一化。
        multisource = None
        penalty = 0.0
        if d_ndvi > -0.02 and record["confirm_count"] >= 2:
            penalty += 0.6 * _clip((d_ndvi + 0.02) / 0.08)  # 迅速复绿
        if record["worldcover"] == 40:
            penalty += 0.4
        groups = {"temporal": temporal, "spatial": spatial,
                  "multisource": multisource}
        weights = {"temporal": 0.45, "spatial": 0.35, "multisource": 0.20}
        present = {k: v for k, v in groups.items() if v is not None}
        total_weight = sum(weights[k] for k in present)
        raw = sum(weights[k] * v for k, v in present.items()) / total_weight \
            if total_weight else 0.0
        score = _clip(raw - 0.15 * penalty) * 100.0
        return {
            "rank_score_continuous": round(score, 1),
            "evidence_coverage": round(total_weight / sum(weights.values()), 3),
            "rank_components": {
                "temporal": round(temporal, 3),
                "spatial": round(spatial, 3),
                "multisource": multisource,
                "penalty": round(penalty, 3),
            },
            "rank_score_note": "同通道可解释连续细排分（0–100，未校准），不是违法概率。",
        }

    # ------------------------------------------------------------- 几何工具
    def _vectorize(self, mask: np.ndarray):
        geoms = []
        for geom, value in raster_shapes(mask.astype("uint8"), mask=mask,
                                         transform=self.transform):
            if int(value) != 1:
                continue
            geoms.append(shp_shape(geom))
        if not geoms:
            return Polygon()
        return unary_union(geoms)

    def _dedupe(self, events: list[dict]) -> list[dict]:
        """空间去重：IoU ≥0.30 或重叠/min(A,B) ≥0.50 或质心 ≤150 m 且有交集。"""
        kept: list[dict] = []
        for record in sorted(events, key=lambda r: -float(r["geom_utm"].area)):
            merged = False
            for other in kept:
                a, b = record["geom_utm"], other["geom_utm"]
                if not a.intersects(b):
                    continue
                inter = a.intersection(b).area
                union = a.union(b).area
                iou = inter / union if union else 0.0
                cover = inter / min(a.area, b.area) if min(a.area, b.area) else 0.0
                dist = a.centroid.distance(b.centroid)
                if iou >= 0.30 or cover >= 0.50 or (dist <= 150 and inter > 0):
                    other["mask"] |= record["mask"]
                    other["geom_utm"] = other["geom_utm"].union(record["geom_utm"])
                    dates = sorted({c["date"] for c in other["cover"]}
                                   | {c["date"] for c in record["cover"]})
                    pool = {c["date"]: c for c in record["cover"]}
                    pool.update({c["date"]: c for c in other["cover"]})
                    other["cover"] = [pool[d] for d in dates]
                    other["first_alarm_date"] = dates[0]
                    other["confirmed_date"] = min(
                        str(other.get("confirmed_date") or dates[-1]),
                        str(record.get("confirmed_date") or dates[-1]))
                    other["last_active_date"] = max(
                        str(other.get("last_active_date") or dates[-1]),
                        str(record.get("last_active_date") or dates[-1]))
                    other["latest_valid_obs_date"] = max(
                        str(other.get("latest_valid_obs_date") or ""),
                        str(record.get("latest_valid_obs_date") or "")) or None
                    lefts = [x for x in (other.get("last_unseen_date"),
                                         record.get("last_unseen_date")) if x]
                    other["last_unseen_date"] = min(lefts) if lefts else None
                    order = {"expanding": 4, "active": 3, "recovery_pending": 2,
                             "observation_gap": 1, "pending": 1,
                             "inactive": 0}
                    current = str(other.get("temporal_state") or "inactive")
                    incoming = str(record.get("temporal_state") or "inactive")
                    if order.get(incoming, 0) > order.get(current, 0):
                        other["temporal_state"] = incoming
                        other["state_reason"] = record.get("state_reason")
                    other["confirm_count"] = len(dates)
                    merged = True
                    break
            if not merged:
                kept.append(record)
        for record in kept:
            geom = record["geom_utm"]
            record["area_px_ha"] = round(
                int(record["mask"].sum()) * (self.settings.pixel_m ** 2) / 10000.0, 4)
            record["area_vec_ha"] = round(geom.area / 10000.0, 4)
            record["area_m2_utm32651"] = round(float(geom.area), 1)
            record["area_rel_error"] = abs(record["area_vec_ha"] - record["area_px_ha"]) \
                / max(record["area_px_ha"], 1e-9)
        return kept

    def _finalize(self, record: dict, base: dict, rank: int) -> dict:
        s = self.settings
        geom = record["geom_utm"]
        centroid = geom.centroid
        e100 = int(round(centroid.x / 100.0))
        n100 = int(round(centroid.y / 100.0))
        yyyymm = record["first_alarm_date"].replace("-", "")[:6]
        event_id = f"YT-MB-{e100:05d}E{n100:05d}N-{yyyymm}"
        geom4326 = shp_transform(
            lambda x, y, z=None: warp_transform(  # type: ignore[arg-type]
                "EPSG:32651", "EPSG:4326", list(x), list(y)),
            geom)
        comp = record["mask"]
        first_obs = record["cover"][0]["obs"]
        conf_obs = record["cover"][-1]["obs"]
        center = warp_transform("EPSG:32651", "EPSG:4326",
                                [centroid.x], [centroid.y])
        area_ha = round(record["area_px_ha"], 2)
        if record["worldcover"] == 40:
            evidence_tier, priority = "B", "P3"
        elif area_ha >= 5.0 and record["confirm_count"] >= 3:
            evidence_tier, priority = "A", "P1"
        elif area_ha >= 1.0:
            evidence_tier, priority = "B", "P2"
        else:
            evidence_tier, priority = "C", "P3"
        scenario = "S1_expand_strip" if record["cover"][0]["strip"][comp].sum() \
            >= record["cover"][0]["bare"][comp].sum() else "S1_expand_bare"
        return {
            "type": "Feature",
            "geometry": json.loads(json.dumps(geom4326.__geo_interface__)),
            "properties": {
                "event_id": event_id,
                "aoi": self.manifest.get("aoi"),
                "scene_type": scenario,
                "detection": "逐像元 SCL + 同季节基线 + 同像元双期确认（albedo/NDVI/BSI/MNDWI）",
                "area_ha": area_ha,
                "area_px_ha": round(record["area_px_ha"], 3),
                "area_m2_utm32651": record["area_m2_utm32651"],
                "area_rel_error": round(record["area_rel_error"], 5),
                "albedo_baseline": _mean(base["albedo"][comp]),
                "ndvi_baseline": _mean(base["ndvi"][comp]),
                "bsi_baseline": _mean(base["bsi"][comp]),
                "albedo_first": _mean(first_obs["albedo"][comp]),
                "ndvi_first": _mean(first_obs["ndvi"][comp]),
                "albedo_latest": _mean(conf_obs["albedo"][comp]),
                "ndvi_latest": _mean(conf_obs["ndvi"][comp]),
                "delta_albedo": _delta(_mean(conf_obs["albedo"][comp]),
                                       _mean(base["albedo"][comp])),
                "delta_ndvi": _delta(_mean(conf_obs["ndvi"][comp]),
                                     _mean(base["ndvi"][comp])),
                "delta_bsi": _delta(_mean(conf_obs["bsi"][comp]),
                                    _mean(base["bsi"][comp])),
                "mndwi_latest": _mean(conf_obs["mndwi"][comp]),
                "valid_ratio_first": round(record["cover"][0]["valid_ratio"], 4),
                "valid_ratio_latest": round(record["cover"][-1]["valid_ratio"], 4),
                "baseline_last_date": base["last_date"],
                "first_alarm_date": record["first_alarm_date"],
                "first_visible_date": record["first_alarm_date"],
                "first_confirm_date": record["confirmed_date"],
                "last_unseen_date": record.get("last_unseen_date"),
                "latest_active_date": record.get("last_active_date"),
                "last_active_date": record.get("last_active_date"),
                "latest_valid_obs_date": record.get("latest_valid_obs_date"),
                # T3：最后尝试日与最新有效观测分列；缺口只推进尝试日。
                "last_attempt_date": record.get("last_attempt_date"),
                "temporal": {
                    "state": record.get("temporal_state"),
                    "state_reason": record.get("state_reason"),
                    "observation_gap": bool(record.get("observation_gap")),
                    "first_visible_date": record["first_alarm_date"],
                    "first_confirm_date": record["confirmed_date"],
                    "last_active_date": record.get("last_active_date"),
                    "latest_valid_obs_date": record.get("latest_valid_obs_date"),
                    "last_attempt_date": record.get("last_attempt_date"),
                    "last_unseen_date": record.get("last_unseen_date"),
                    "core_version": record.get("core_version"),
                    "episode_state": None,
                    "episode_gap_reason": None,
                },
                "change_interval": [record.get("last_unseen_date"),
                                    record["first_alarm_date"]],
                "confirmed_date": record["confirmed_date"],
                "latest_obs_date": record.get("latest_valid_obs_date"),
                "core_version": record.get("core_version"),
                "confirm_count": int(record["confirm_count"]),
                "first_scene_ids": record["first_scene_ids"],
                "confirm_scene_ids": record["confirm_scene_ids"],
                "scene_ids": sorted({sid for c in record["cover"]
                                     for sid in c["scene_ids"]}),
                "hist_bare_years": int(np.nanmax(base["bare_years"][comp])),
                "slope_deg": record["slope_deg"],
                "tpi_abs_m": record["tpi_abs_m"],
                "terrain_unknown": bool(record["terrain_unknown"]),
                "worldcover": record["worldcover"],
                "worldcover_bare_frac": record.get("worldcover_bare_frac"),
                "edge_adjacency": record.get("edge_adjacency"),
                "core_min_dist_m": record.get("core_min_dist_m"),
                "rank_score_continuous": record.get("rank_score_continuous"),
                "evidence_coverage": record.get("evidence_coverage"),
                "rank_components": record.get("rank_components"),
                "rank_score_note": record.get("rank_score_note"),
                "funnel_blocked_stage": None,
                "centroid_lonlat": [round(float(center[0][0]), 6),
                                    round(float(center[1][0]), 6)],
                "source": "Copernicus Sentinel-2 L2A（Earth Search 公开 COG）",
                "activity_status": "疑似采石面扩边（双期确认）",
                "compliance_status": "许可待核",
                "observation_status": "valid",
                "disposition_status": "待研判",
                "evidence_tier": evidence_tier,
                "priority": priority,
                "rank": rank,
                "scale_mode": self.manifest["scenes"][0].get("scale_mode"),
            },
        }

    # --------------------------------------------------------------- 证据
    def write_10m_previews(self, results: dict, out_dir: Path,
                           max_events: int = 10) -> dict:
        """输出人工复核用 10 m 前后真彩/假彩对比图（含日期与数据署名）。"""
        from . import fetch as fetch_mod

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        obs_all = results.get("observations") or []
        base = results["baseline"]
        written = []
        for feature in results["events"][:max_events]:
            props = feature["properties"]
            event_id = props["event_id"]
            mask = results["masks"].get(event_id)
            meta = (results.get("meta") or {}).get(event_id) or {}
            cover = meta.get("cover") or []
            if mask is None or not cover:
                continue
            baseline_obs = self._pick_baseline_obs(obs_all, mask, base)
            if baseline_obs is None:
                continue
            rows, cols = np.where(mask)
            if not rows.size:
                continue
            from rasterio.warp import transform_bounds

            x0, y0 = self.transform * (int(cols.min()), int(rows.min()))
            x1, y1 = self.transform * (int(cols.max()) + 1, int(rows.max()) + 1)
            bbox = list(transform_bounds("EPSG:32651", "EPSG:4326",
                                         x0, y1, x1, y0, densify_pts=21))
            grid_transform, grid_h, grid_w = fetch_mod._grid_for(bbox, "EPSG:32651", 10)
            grid = ("EPSG:32651", grid_transform, grid_h, grid_w)
            for label, obs in (("baseline", baseline_obs),
                               ("latest", cover[-1]["obs"])):
                scene = obs["scene"]
                item = {
                    "id": scene["scene_id"],
                    "properties": {
                        "_scale_mode": scene.get("scale_mode") or "scale_only",
                        "_boa_add_offset": 0.0,
                        "_reflectance_scale": 0.0001,
                    },
                    "assets": {band: {"href": href}
                               for band, href in (scene.get("asset_hrefs") or {}).items()},
                }
                stack = fetch_mod.read_stack(
                    [item], bbox, resolution=10, grid=grid,
                    bands=("red", "green", "blue", "nir"), workers=4)
                red = stack["bands"]["red"][0]
                green = stack["bands"]["green"][0]
                blue = stack["bands"]["blue"][0]
                nir = stack["bands"]["nir"][0]
                caption = (f"{event_id} {label} {scene.get('date')} "
                           f"{scene.get('tile')} Sentinel-2 L2A")
                for mode, rgb in (
                        ("truecolor", (red, green, blue)),
                        ("falsecolor", (nir, red, green))):
                    path = out_dir / f"{event_id}_{label}_{mode}.png"
                    _render_rgb(path, rgb, caption)
                    written.append(str(path))
            for mode in ("truecolor", "falsecolor"):
                pair = out_dir / f"{event_id}_compare_{mode}.png"
                _stack_pair(
                    out_dir / f"{event_id}_baseline_{mode}.png",
                    out_dir / f"{event_id}_latest_{mode}.png", pair)
                written.append(str(pair))
        return {"files": written}

    def _pick_baseline_obs(self, observations: list[dict], mask: np.ndarray,
                           base: dict) -> dict | None:
        best = None
        best_key = None
        for obs in observations:
            year = int(obs["scene"].get("year") or 0)
            if year not in self.settings.baseline_years:
                continue
            inside = obs["valid"][mask]
            if not inside.size:
                continue
            ratio = float(inside.mean())
            if ratio < self.settings.min_valid_ratio:
                continue
            key = (obs["scene"].get("date") or "", ratio)
            if best_key is None or key > best_key:
                best, best_key = obs, key
        return best

    def write_evidence(self, results: dict, out_dir: Path,
                       max_events: int = 10) -> dict:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        provenance = {"generated_at": results["summary"]["generated_at"],
                      "aoi": self.manifest.get("aoi"),
                      "events": []}
        for feature in results["events"][:max_events]:
            props = feature["properties"]
            event_id = props["event_id"]
            mask = results.get("masks", {}).get(event_id)
            if mask is None:
                continue
            mask_path = out_dir / f"mask_{event_id}.tif"
            osc.save_raster(mask_path, {"mask": mask.astype("float32")},
                            ["mask"], self.transform, dtype="float32", nodata=0.0)
            geom_path = out_dir / f"geom_{event_id}.geojson"
            geom_path.write_text(json.dumps(
                {"type": "FeatureCollection", "features": [feature]},
                ensure_ascii=False, indent=1), encoding="utf-8")
            provenance["events"].append({
                "event_id": event_id,
                "scene_ids": props["scene_ids"],
                "first_alarm_date": props["first_alarm_date"],
                "confirmed_date": props["confirmed_date"],
                "mask": {"file": mask_path.name, "sha256": _sha256(mask_path)},
                "geom": {"file": geom_path.name, "sha256": _sha256(geom_path)},
                "area_m2_utm32651": props["area_m2_utm32651"],
                "area_px_ha": props["area_px_ha"],
                "scale_mode": props.get("scale_mode"),
            })
        path = out_dir / "provenance_manifest.json"
        path.write_text(json.dumps(provenance, ensure_ascii=False, indent=1),
                        encoding="utf-8")
        return {"out_dir": str(out_dir),
                "provenance": str(path),
                "provenance_sha256": _sha256(path)}


def _render_rgb(path: Path, rgb: tuple[np.ndarray, ...], caption: str,
                scale: float = 0.30) -> None:
    """把反射率三通道渲染成 PNG，并加一行日期/瓦片/署名。"""
    from PIL import Image, ImageDraw

    channels = []
    for band in rgb:
        arr = np.nan_to_num(np.asarray(band, dtype="float32"), nan=0.0)
        img = np.clip(arr / scale, 0.0, 1.0) ** (1.0 / 2.2) * 255.0
        channels.append(img.astype("uint8"))
    pixels = np.stack(channels, axis=-1)
    image = Image.fromarray(pixels, mode="RGB")
    strip = 16
    canvas = Image.new("RGB", (image.width, image.height + strip), (255, 255, 255))
    canvas.paste(image, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.text((3, image.height + 2), caption[:120], fill=(0, 0, 0))
    canvas.save(path)


def _stack_pair(top: Path, bottom: Path, dest: Path) -> None:
    from PIL import Image

    a = Image.open(top).convert("RGB")
    b = Image.open(bottom).convert("RGB")
    width = max(a.width, b.width)
    canvas = Image.new("RGB", (width, a.height + b.height + 4), (255, 255, 255))
    canvas.paste(a, (0, 0))
    canvas.paste(b, (0, a.height + 4))
    canvas.save(dest)


def _mean(values: np.ndarray) -> float | None:
    arr = np.asarray(values, dtype="float32")
    finite = arr[np.isfinite(arr)]
    return round(float(finite.mean()), 4) if finite.size else None


def _delta(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round(float(a) - float(b), 4)


def _candidate_id(aoi: str | None, geom, first_date: str,
                  confirm_date: str) -> str:
    """小斑候选稳定键：AOI + 规范几何（WKB）+ 首见/确认日期。"""
    payload = "|".join([
        str(aoi or ""),
        geom.wkb.hex() if hasattr(geom, "wkb") else str(geom),
        str(first_date), str(confirm_date),
    ])
    return "SC-" + hashlib.sha256(payload.encode()).hexdigest()[:12]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
