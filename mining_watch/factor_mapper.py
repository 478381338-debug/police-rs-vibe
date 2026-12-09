"""统一因子映射器（方案 §5.1）。

取代 `mining_watch/evidence.py::derive_candidate_factors` 与
`scripts/yantai_merge_multisource.py::_f01.._qualities` 两套重复且阈值冲突的
派生逻辑：只把候选里已测量的字段翻成因子/负因子/质量门，缺字段就不写该因子，
不补 0、不猜结论。

两级质量门：
- 传感器级（sensor_quality）：单模态失效只把该模态因子置 null，记录原因；
- 全局级（quality Q01/Q02/Q03）：只有所有主物理模态同时失效、低于 MMU 或
  无可用基线时才触发，强制 priority=Q。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

# 与方案 §8 一致的派生阈值（不是检测阈值）；统一后 evidence/merge 共用。
DELTA_BSI_ENTRY = 0.10
DELTA_BSI_STRONG = 0.12
DELTA_NDVI = -0.10
DELTA_NDVI_STRONG = -0.20
DELTA_NDTI = 0.05
DELTA_NDTI_STRONG = 0.10
MIN_AREA_HA = 0.5
PERSISTENT_BARE_YEARS = 2
CROPLAND_HARD = 0.60
CROPLAND_SOFT = 0.30
VALID_FRAC_MIN = 0.80
MMU_AREA_M2 = 1200.0
S1_STRONG_DB = 3.0
S1_WEAK_DB = 1.5
VIIRS_CF_MIN = 3.0
VIIRS_RING_LIGHT_MAX = 10.0
INSAR_COHERENCE_MIN = 0.35
HIGHRES_REGISTRATION_MAX_PX = 1.0

# N06 水体/消落带判定（派生阈值，不是新的检测阈值）。
WATER_HARD_P50 = 0.40
WATER_HARD_BASE = 0.40
WATER_HARD_BASE_FRAC = 0.30
WATER_DRAWDOWN_MAX = 0.60
WATER_DRAWDOWN_SLOPE = 2.0
WATER_LEGACY_RESIDUAL_MAX = 0.25
WATER_LEGACY_SLOPE = 1.0
WATER_SOFT_P50 = 0.20
WATER_SOFT_MAX = 0.50
WATER_SOFT_WET_SUM = 0.35
WATER_SLOPE_EXEMPT = 8.0
WATER_SLOPE_CAP = 0.33


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _as_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if value:
        return str(value)[:10]
    return None


def _permit_block(props: dict, as_of: str | None,
                  factors: list[dict], negatives: list[dict]) -> None:
    permit = props.get("permit") if isinstance(props.get("permit"), dict) else None
    if permit is None:
        return
    inside = bool(permit.get("inside_permit"))
    overlap = _num(permit.get("overlap_ratio"))
    outside_area = _num(permit.get("outside_area_m2"))
    encroach = _num(permit.get("max_encroach_dist_m"))
    if inside:
        note14 = ("与已导入许可范围重叠"
                  + (f" {overlap:.0%}" if overlap is not None else "")
                  + "；矿种、有效期与边界精度待核")
    elif overlap is not None and overlap > 0:
        note14 = (f"与许可范围部分重叠 {overlap:.0%}"
                  + (f"、界外面积 {outside_area:.0f} m²" if outside_area is not None else "")
                  + (f"、最大越界距离 {encroach:.0f} m" if encroach is not None else "")
                  + "；疑似越界扩张，不触发 N03 降权")
    else:
        note14 = "未与已导入许可/蓝线相交；台账可能不完整，不能据此认定无证"
    factors.append({
        "id": "F14",
        "strength": 0.33,
        "observed_at": None,
        "source": "L8 mining_permits.geojson / river_redline.geojson",
        "note": note14,
        "derived": True,
    })
    valid_until = str(permit.get("permit_valid_until") or "")[:10]
    expired = False
    if valid_until:
        try:
            expired = valid_until < str(as_of or date.today().isoformat())[:10]
        except Exception:
            expired = False
        if expired:
            factors.append({
                "id": "F15",
                "strength": 0.33,
                "observed_at": valid_until,
                "source": "L8 许可有效期字段",
                "note": f"许可记录有效期至 {valid_until}，已过期但需核对换证/延续记录",
                "derived": True,
            })
    if inside and not expired:
        negatives.append({
            "id": "N03",
            "strength": 0.67,
            "note": ("位于已导入许可范围内，转合规观察；"
                     "矿种/有效期/范围未核，不直接判定合法"),
        })


def _f01_optical(props: dict, factors: list[dict], as_of: str | None = None) -> None:
    r_bsi = _num(props.get("r_bsi"))
    delta_bsi = _num(props.get("delta_bsi"))
    bsi = _num(props.get("BSI"))
    area_ha = _num(props.get("area_ha"))
    if area_ha is None:
        area_m2 = _num(props.get("area_m2_utm32651"))
        area_ha = round(area_m2 / 10000.0, 4) if area_m2 is not None else None
    bare_years = _num(props.get("bare_years")) or 0.0
    persistent = bool(props.get("persistent_bare")) or bare_years >= PERSISTENT_BARE_YEARS
    summer_frac = _num(props.get("summer_bare_frac"))
    summer_bare = bool(props.get("summer_bare")) and (summer_frac or 0.0) >= 0.5
    change = max([v for v in (r_bsi, delta_bsi) if v is not None], default=None)
    if change is None and not persistent:
        return
    if persistent or (change is not None and change >= DELTA_BSI_ENTRY):
        strength = 0.67
    elif (change is not None and change > 0) or summer_bare:
        strength = 0.33
    else:
        return
    parts: list[str] = []
    if change is not None:
        parts.append(f"ΔBSI≈{change:.3f}")
    if bsi is not None:
        parts.append(f"BSI={bsi:.3f}")
    if persistent:
        parts.append(f"持续裸 {bare_years:.0f} 年")
    if summer_frac is not None:
        parts.append(f"夏季裸 {summer_frac:.0%}")
    if area_ha is not None:
        parts.append(f"图斑 {area_ha:.2f} ha")
    if area_ha is not None and area_ha < MIN_AREA_HA:
        strength = min(strength, 0.33)
        parts.append("面积<0.5 ha，强度封顶 0.33")
    parts.append("单源光学，强度上限 0.67")
    factors.append({
        "id": "F01",
        "strength": strength,
        "observed_at": (props.get("observed_at") or props.get("last_alarm")
                       or props.get("t1") or as_of),
        "source": "Sentinel-2 L2A（候选属性）",
        "note": "；".join(parts),
        "derived": True,
    })


def _f12_vegetation(props: dict, factors: list[dict]) -> None:
    d_ndvi = _num(props.get("d_ndvi") if props.get("d_ndvi") is not None
                  else props.get("delta_ndvi"))
    if d_ndvi is None or d_ndvi >= DELTA_NDVI:
        return
    factors.append({
        "id": "F12",
        "strength": 0.67 if d_ndvi <= DELTA_NDVI_STRONG else 0.33,
        "observed_at": props.get("observed_at"),
        "source": "GEE S2_SR_HARMONIZED NDVI",
        "note": f"ΔNDVI={d_ndvi:+.3f}；植被胁迫/清除，单源光学",
        "derived": True,
    })


def _f11_river(props: dict, factors: list[dict]) -> None:
    d_ndti = _num(props.get("d_ndti") if props.get("d_ndti") is not None
                  else props.get("delta_ndti"))
    if d_ndti is None or d_ndti < DELTA_NDTI:
        return
    factors.append({
        "id": "F11",
        "strength": 0.67 if d_ndti >= DELTA_NDTI_STRONG else 0.33,
        "observed_at": props.get("observed_at"),
        "source": "GEE S2 河道水体 NDTI",
        "note": f"ΔNDTI={d_ndti:+.3f}；浑浊羽流线索，需水位/流量对照",
        "derived": True,
    })


def _f03_s1(props: dict, factors: list[dict]) -> None:
    # 分轨字段优先：desc 优先、asc 回退，绝不把两轨数值平均。
    strength = _num(props.get("s1_strength"))
    dvv = _num(props.get("dvv_db"))
    dvh = _num(props.get("dvh_db"))
    orbit = props.get("s1_orbit_used")
    if dvv is None and dvh is None:
        for suffix, name in (("desc", "DESCENDING"), ("asc", "ASCENDING")):
            cand_vv = _num(props.get(f"dvv_{suffix}_db"))
            cand_vh = _num(props.get(f"dvh_{suffix}_db"))
            cand_strength = _num(props.get(f"s1_strength_{suffix}"))
            if cand_vv is not None or cand_vh is not None:
                dvv, dvh = cand_vv, cand_vh
                orbit = name
                if strength is None:
                    strength = cand_strength
                break
    if strength is None and (dvv is not None or dvh is not None):
        magnitude = max([abs(v) for v in (dvv, dvh) if v is not None], default=0.0)
        if magnitude >= S1_STRONG_DB:
            strength = 0.67
        elif magnitude >= S1_WEAK_DB:
            strength = 0.33
    if not strength or strength <= 0:
        return
    factors.append({
        "id": "F03",
        "strength": min(0.67, strength),
        "observed_at": props.get("observed_at"),
        "source": "L4 CDSE S1 GRD 同轨 VV/VH 振幅变化",
        "note": (f"ΔVV={dvv:+.2f} dB" if dvv is not None else "")
                + (f"、ΔVH={dvh:+.2f} dB" if dvh is not None else "")
                + (f"（{orbit}）" if orbit else "")
                + "；SAR 振幅突变只提示堆体/粗糙度变化，不单独定性",
        "derived": True,
    })


def _f09_viirs(props: dict, factors: list[dict],
               sensor_quality: dict[str, dict]) -> None:
    viirs = props.get("viirs") if isinstance(props.get("viirs"), dict) else None
    if viirs is None:
        return
    cf = _num(viirs.get("cf_cvg"))
    ring = _num(viirs.get("L_ring"))
    valid = viirs.get("f09_valid")
    if (cf is not None and cf < VIIRS_CF_MIN) or valid is False:
        sensor_quality["viirs"] = {
            "status": "insufficient_coverage",
            "cf_cvg": cf,
            "note": f"VIIRS 有效覆盖 cf_cvg={cf}<3：F09 记 null，不参与评级",
        }
        return
    if ring is not None and ring > VIIRS_RING_LIGHT_MAX:
        sensor_quality["viirs"] = {
            "status": "urban_light_overflow",
            "L_ring": ring,
            "note": (f"背景环带 L_ring={ring:.1f}>10 nW 处于城镇/主干道光溢流区："
                     "VIIRS 无法分辨矿区照明，F09 记 null"),
        }
        return
    ratio = _num(viirs.get("yoy_ratio"))
    delta = _num(viirs.get("yoy_delta"))
    l_net = _num(viirs.get("L_net"))
    if ratio is None and delta is None:
        return
    if ratio is not None and ratio >= 2.0:
        strength = 0.67
    elif ratio is not None and ratio >= 1.3:
        strength = 0.33
    elif delta is not None and delta >= 0.5:
        strength = 0.33
    else:
        return
    factors.append({
        "id": "F09",
        "strength": strength,
        "observed_at": f"{viirs.get('month')}-15" if viirs.get("month") else None,
        "source": "GEE NOAA/VIIRS/DNB（cf_cvg>=3）",
        "reliability": 0.35,
        "note": (f"相对上年同月 Δ={delta:+.3f}" if delta is not None else "")
                + (f"，比值 {ratio:.2f}" if ratio is not None else "")
                + (f"，L_net={l_net:.2f}" if l_net is not None else "")
                + "；~463 m 弱辅助，仅作旁证",
        "derived": True,
    })


def _f10_insar(props: dict, factors: list[dict],
               sensor_quality: dict[str, dict]) -> None:
    insar = props.get("insar") if isinstance(props.get("insar"), dict) else None
    if insar is None and props.get("insar_coherence") is not None:
        insar = {"coherence": props.get("insar_coherence")}
    if insar is None:
        return
    low_support = bool(insar.get("low_spatial_support"))
    try:
        px = int(insar.get("valid_pixel_count"))
        if px <= 2:
            low_support = True
    except (TypeError, ValueError):
        px = None
    try:
        span = float(insar.get("span_days"))
        if span < 180.0:
            low_support = True
    except (TypeError, ValueError):
        span = None
    if low_support:
        # 空间支撑不足/短基线：F10 各分项封顶 0.33，且禁止“年垂直沉降”表述。
        sensor_quality["insar"] = {
            "status": "low_spatial_support",
            "valid_pixel_count": px,
            "span_days": span,
            "note": ("有效相干像元≤2 或观测跨度<180 天：仅保留短基线 LOS "
                     "视线向速率辅助信号，F10 封顶 0.33，不作年垂直沉降"),
        }
    coherence = _num(insar.get("coherence"))
    if coherence is not None and coherence < INSAR_COHERENCE_MIN:
        # BUG-5：失相干是传感器级质量门，不触发全局 Q01。
        sensor_quality["insar"] = {
            "status": "decorrelated",
            "coherence": round(coherence, 3),
            "note": (f"InSAR 失相干（coherence={coherence:.2f}<0.35）："
                     "F10 记 null，不补 0；不否决光学/高分等独立证据"),
        }
        return
    strength = insar.get("strength")
    funnel = _num(insar.get("d1_funnel_contrast_mm_yr"))
    if funnel is None:
        funnel = _num(props.get("insar_funnel_contrast_mm_yr"))
    ccd = bool(insar.get("d2_ccd") or props.get("insar_ccd"))
    specific = False
    if ccd:
        factors.append({
            "id": "F10_ccd",
            "strength": 0.33 if low_support else 0.67,
            "observed_at": insar.get("reference_date") or insar.get("observed_at"),
            "source": "CDSE Sentinel-1 IW SLC 局地失相干 CCD（D2）",
            "note": ("背景高相干而图斑内相干性崩塌：地表强物理扰动线索"
                     "（优先冬季 11 月–次年 3 月高相干窗口）"),
            "derived": True,
        })
        specific = True
    if funnel is not None and funnel <= -10.0:
        factors.append({
            "id": "F10_disp",
            "strength": 0.33 if low_support else 0.67,
            "observed_at": insar.get("reference_date") or insar.get("observed_at"),
            "source": "CDSE S1 SLC 去趋势沉降漏斗（D1）",
            "note": (f"去趋势漏斗对比度 {funnel:.1f} mm/yr（核区减外环）"
                     + ("；low_spatial_support，仅作辅助信号" if low_support else "")),
            "derived": True,
        })
        specific = True
    if specific:
        return
    if strength is None:
        return
    factors.append({
        "id": "F10",
        "strength": min(float(strength), 0.33) if low_support else strength,
        "observed_at": insar.get("reference_date") or insar.get("observed_at"),
        "source": "CDSE Sentinel-1 IW SLC 同轨 InSAR",
        "note": (f"LOS {insar.get('vel_mm_yr')} mm/yr，相干性 {insar.get('coherence')}；"
                 + str(insar.get("note") or ""))[:300],
        "derived": True,
    })


def _f13_history(props: dict, factors: list[dict]) -> None:
    hist_years = _num(props.get("hist_bare_years"))
    reexploit = bool(props.get("reexploitation"))
    if hist_years is not None and hist_years >= 1:
        parts = [f"历史裸地 {hist_years:.0f} 年"]
        first_year = props.get("first_bare_year")
        if first_year:
            parts.append(f"最早 {first_year}")
        parts.append("闭矿/修复后再次扰动" if reexploit else "历史老坑上下文，非违法证据")
        factors.append({
            "id": "F13",
            "strength": 0.67 if reexploit else 0.33,
            "observed_at": None,
            "source": "L6 Landsat 2000–2024 历史裸地频率",
            "note": "；".join(parts),
            "derived": True,
        })
    elif props.get("near_known"):
        dist = _num(props.get("distance_known_m"))
        kind = props.get("nearest_known_kind") or ""
        factors.append({
            "id": "F13",
            "strength": 0.33,
            "observed_at": None,
            "source": "候选字段 near_known/distance_known_m",
            "note": (f"距 {props.get('nearest_known') or '已知矿点'}"
                     + (f" {dist:.0f} m" if dist is not None else "")
                     + (f"（{kind}）" if kind else "")
                     + "；邻近不是许可范围，也不是违法证据"),
            "derived": True,
        })


def _negatives(props: dict, negatives: list[dict]) -> None:
    # N05 高分目视排除：人工看过亚米/2 m 影像后判为误报，仅降权不覆写处置态。
    highres_label = str(props.get("highres_label") or "").strip().lower()
    if highres_label == "excluded":
        negatives.append({
            "id": "N05",
            "strength": 0.67,
            "note": ("高分目视复核已排除"
                     + (f"（{props.get('highres_reason_code')}）"
                        if props.get("highres_reason_code") else "")
                     + "；只降排序分，人工处置态不变"),
        })
    # N01 物候：夏季返绿 / 动态地类恢复概率高 / 农事节律成立。
    phenology = str(props.get("phenology_class") or "") == "green_summer"
    recovery = _num(props.get("dw_recovery"))
    crops_iqr = _num(props.get("dw_crops_iqr"))
    summer_recovery = _num(props.get("dw_summer_veg_recovery"))
    farm_rhythm = (crops_iqr is not None and crops_iqr >= 0.25
                   and summer_recovery is not None and summer_recovery >= 0.15)
    if phenology or (recovery is not None and recovery >= 0.50) or farm_rhythm:
        ndvi = _num(props.get("summer_ndvi"))
        notes = []
        if phenology:
            notes.append("夏季返绿（phenology_class=green_summer"
                         + (f"，summer_ndvi={ndvi:.2f}" if ndvi is not None else "") + "）")
        if recovery is not None and recovery >= 0.50:
            notes.append(f"Dynamic World 物候恢复概率 {recovery:.2f}")
        if farm_rhythm:
            notes.append(f"DW 耕作震荡 IQR={crops_iqr:.2f}、生长季回升 {summer_recovery:.2f}")
        negatives.append({
            "id": "N01",
            "strength": 0.67 if phenology else 0.33,
            "note": "；".join(notes) + "：物候/农事解释优先，不能排除季节性裸化",
        })

    # N02 农田：动态地类优先于 2021 静态底图；静态底图只作历史基底。
    crop_static = _num(props.get("cropland_frac"))
    crop_dynamic = _num(props.get("dw_crops_p50"))
    crops_max = _num(props.get("dw_crops_max"))
    crop = crop_dynamic if crop_dynamic is not None else crop_static
    crop_source = ("Dynamic World 目标期" if crop_dynamic is not None
                   else ("WorldCover 2021" if crop_static is not None else None))
    ae_dist = _num(props.get("ae_cosine_dist"))
    slope = _num(props.get("slope_deg"))
    rect = _num(props.get("rectangularity"))
    aspect = _num(props.get("aspect_ratio"))
    explicit = _num(props.get("negative_n02_strength"))
    strength = explicit
    note = ""
    if strength is None and crop is not None and crop >= CROPLAND_SOFT:
        strength = 1.0 if crop >= CROPLAND_HARD else 0.33
        note = f"{crop_source} 耕地占比/概率 {crop:.0%}"
        if crop_source == "Dynamic World 目标期" and crop_static is not None:
            note += "（动态地类优先，2021 静态底图仅作历史基底）"
    if strength is None and crop is None and crops_max is not None and crops_max >= 0.70:
        strength = 0.33
        note = f"Dynamic World 耕地 max={crops_max:.2f}（p50 缺失，仅软降权）"
    if strength is not None:
        if (slope is not None and slope < 3.0 and rect is not None and rect >= 0.72
                and aspect is not None and aspect >= 1.5):
            strength = 1.0
            note += (f"；坡度 {slope:.1f}°、矩形度 {rect:.2f}、长宽比 {aspect:.1f}，"
                     "平坦规则条田")
        if slope is not None and slope >= 8.0:
            strength = min(strength, 0.33)
            note += f"；坡度 {slope:.1f}°≥8°，静态耕地先验降为软降权"
        if ae_dist is not None and ae_dist >= 0.25 and strength > 0.33:
            strength = 0.33
            note += f"；AlphaEarth 余弦变化 {ae_dist:.2f}≥0.25，地表语义跃迁，降为软降权"
        elif (ae_dist is not None and ae_dist < 0.12
              and crop_dynamic is not None and crop_dynamic >= 0.45):
            strength = max(strength, 0.67)
            note += f"；多模态年度嵌入变化小（{ae_dist:.2f}），支持常规农事解释"
        negatives.append({
            "id": "N02",
            "strength": strength,
            "note": note + "；软降权，不硬删除",
        })

    # N06 水体/消落带/库塘：只作用于非河道候选，河道采砂/水色异常逻辑零改动。
    if (str(props.get("channel") or "") == "river"
            or str(props.get("layer") or "") == "river_candidate"):
        return
    water_p50 = _num(props.get("dw_water_p50"))
    water_max = _num(props.get("dw_water_max"))
    base_water = _num(props.get("dw_base_water_p50"))
    base_frac = _num(props.get("base_water_frac"))
    flooded = _num(props.get("dw_flooded_veg_p50"))
    water_slope = _num(props.get("slope_deg"))
    tpi = _num(props.get("tpi"))
    hard_notes: list[str] = []
    soft_notes: list[str] = []
    if water_p50 is not None and water_p50 >= WATER_HARD_P50:
        hard_notes.append(f"目标期 Dynamic World 水体概率 p50={water_p50:.2f}")
    if base_water is not None and base_water >= WATER_HARD_BASE:
        hard_notes.append(f"基线期水体概率 p50={base_water:.2f}")
    if base_frac is not None and base_frac >= WATER_HARD_BASE_FRAC:
        hard_notes.append(f"2022–2024 基线水体频率 {base_frac:.2f}")
    if (water_max is not None and water_max >= WATER_DRAWDOWN_MAX
            and water_slope is not None and water_slope <= WATER_DRAWDOWN_SLOPE
            and tpi is not None and tpi <= 0.0):
        hard_notes.append(
            f"消落带组合：水体 max={water_max:.2f}、坡度 {water_slope:.1f}°、TPI {tpi:.2f}")
    legacy_note = ""
    if not hard_notes and water_p50 is None:
        classes = [_num(props.get(key)) for key in
                   ("dw_crops_p50", "dw_bare_p50", "dw_trees_p50", "dw_built_p50")]
        if (all(value is not None for value in classes)
                and sum(classes) < WATER_LEGACY_RESIDUAL_MAX
                and water_slope is not None and water_slope <= WATER_LEGACY_SLOPE
                and tpi is not None and tpi < 0.0):
            legacy_note = (f"旧版 L2 兼容推断：四类残余合计 {sum(classes):.3f}<"
                           f"{WATER_LEGACY_RESIDUAL_MAX:g}、坡度 {water_slope:.1f}°、"
                           f"TPI {tpi:.2f}，平洼地形非采矿四类")
    if not hard_notes and not legacy_note:
        if water_p50 is not None and WATER_SOFT_P50 <= water_p50 < WATER_HARD_P50:
            soft_notes.append(f"目标期水体概率 p50={water_p50:.2f}")
        if water_max is not None and water_max >= WATER_SOFT_MAX:
            soft_notes.append(f"目标期水体概率 max={water_max:.2f}（季节性）")
        if (water_p50 is not None and flooded is not None
                and water_p50 + flooded >= WATER_SOFT_WET_SUM):
            soft_notes.append(
                f"水体+洪水植被合计 {water_p50 + flooded:.2f}")
    strength = 1.0 if (hard_notes or legacy_note) else (0.67 if soft_notes else None)
    if strength is not None:
        if legacy_note:
            note = legacy_note + "：仅用于旧版 L2 立即止血，需重采 L2 复核"
        else:
            note = "；".join(hard_notes or soft_notes)
        if water_slope is not None and water_slope >= WATER_SLOPE_EXEMPT:
            strength = WATER_SLOPE_CAP
            note += (f"；坡度 {water_slope:.1f}°≥{WATER_SLOPE_EXEMPT:g}°，"
                     "丘陵采坑边坡积水仅保留提示，不否决采矿线索")
        negatives.append({
            "id": "N06",
            "strength": strength,
            "note": note + "；不硬删除，转水体观察待复核",
        })


def _qualities(props: dict, quality: list[dict],
               sensor_quality: dict[str, dict]) -> None:
    valid = _num(props.get("valid_frac"))
    if valid is not None and valid < VALID_FRAC_MIN:
        quality.append({
            "id": "Q01",
            "strength": 1.0,
            "note": f"对象有效观测比例 {valid:.2f} < {VALID_FRAC_MIN:.2f}；"
                    "q<0.8 的日期不自动判读",
        })
    area_m2 = _num(props.get("area_m2_utm32651"))
    if area_m2 is not None and area_m2 < MMU_AREA_M2:
        quality.append({
            "id": "Q02",
            "strength": 1.0,
            "note": f"图斑 {area_m2:.0f} m² < 3 个 20 m 像元（1200 m²），分辨率不匹配",
        })
    if props.get("baseline_insufficient") is True:
        quality.append({
            "id": "Q03",
            "strength": 1.0,
            "note": "基线有效月数不足 8 个月；先补基线，不参与结论",
        })
    # 高分配准误差 >1 px：只封该高分因子，不连带否决光学主序。
    highres = props.get("highres") if isinstance(props.get("highres"), dict) else None
    registration = _num((highres or {}).get("registration_error_px"))
    if registration is not None and registration > HIGHRES_REGISTRATION_MAX_PX:
        sensor_quality["highres"] = {
            "status": "registration_error",
            "registration_error_px": registration,
            "note": (f"高分配准误差 {registration:.2f} px > 1.0 px："
                     "高分因子降为不可判，不否决光学主序"),
        }


def map_candidate_factors(props: dict, *, as_of: Any = None) -> dict:
    """候选属性 → 统一因子/负因子/双级质量门。

    返回 {factors, negatives, quality, sensor_quality, notes}；调用方负责
    情景路由与最终评级。缺失字段一律不写因子。
    """
    as_of_str = _as_date(as_of)
    factors: list[dict] = []
    negatives: list[dict] = []
    quality: list[dict] = []
    sensor_quality: dict[str, dict] = {}
    notes: list[str] = []

    _f01_optical(props, factors, as_of_str)
    _f12_vegetation(props, factors)
    if props.get("channel") == "river" or props.get("layer") == "river_candidate":
        _f11_river(props, factors)
    _f09_viirs(props, factors, sensor_quality)
    _f10_insar(props, factors, sensor_quality)
    _f03_s1(props, factors)
    _f13_history(props, factors)
    _permit_block(props, as_of_str, factors, negatives)
    _negatives(props, negatives)
    _qualities(props, quality, sensor_quality)

    ae_dist = _num(props.get("ae_cosine_dist"))
    if ae_dist is not None:
        notes.append(f"AlphaEarth 年度余弦变化 {ae_dist:.3f}（仅辅助排序，不单独构成证据）")
    slope = _num(props.get("slope_deg"))
    if slope is not None:
        notes.append(f"DEM 坡度 {slope:.1f}°（地形约束，仅用于分离平原条田与丘陵采坑）")

    return {
        "factors": factors,
        "negatives": negatives,
        "quality": quality,
        "sensor_quality": sensor_quality,
        "notes": notes,
    }


__all__ = ["map_candidate_factors", "DELTA_BSI_ENTRY", "VALID_FRAC_MIN",
           "MMU_AREA_M2", "INSAR_COHERENCE_MIN", "VIIRS_CF_MIN"]