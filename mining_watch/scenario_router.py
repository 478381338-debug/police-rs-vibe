"""自动情景路由器（方案 §4.1）。

改变“所有候选默认进入 S1”的现状：按 AOI 类型、河道走廊、历史老坑/复采、
地形环带与雷达/形变信号，自动路由 S1/S2/S3/S5/S6/S7，并返回情景专属
检测阈值包。路由只决定“用哪套模型”，不构成违法认定。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCENARIOS = {
    "S1": "露天采坑新增/扩张",
    "S2": "地下硐采/井工偷挖",
    "S3": "矿区违规建筑/临时设施",
    "S4": "运输/外运异常",
    "S5": "河道采砂",
    "S6": "堆场/排土场/尾矿",
    "S7": "废弃矿山复采",
    "S8": "河道侵占",
    "S9": "水体扰动/水色异常",
}

# 情景专属检测阈值包（land BSI 通道）；S5 不走陆地检测器。
DETECTION_PACKS: dict[str, dict[str, float]] = {
    "S1": {"delta_bsi": 0.10, "ndvi_drop": 0.15, "z": 3.0, "min_area_m2": 3000},
    "S2": {"delta_bsi": 0.06, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 2000},
    "S3": {"delta_bsi": 0.05, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 1200},
    "S4": {"delta_bsi": 0.10, "ndvi_drop": 0.10, "z": 3.0, "min_area_m2": 1200},
    "S5": {"delta_bsi": 0.12, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 500},
    "S6": {"delta_bsi": 0.08, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 2000},
    "S7": {"delta_bsi": 0.08, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 2000},
    "S8": {"delta_bsi": 0.12, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 500},
    "S9": {"delta_bsi": 0.08, "ndvi_drop": 0.05, "z": 2.5, "min_area_m2": 300},
}

RIVER_TARGET_SCENARIOS = {
    "sand": "S5",
    "encroach": "S8",
    "water_anomaly": "S9",
}


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


@dataclass
class ScenarioRoute:
    primary: str
    secondary: list[str] = field(default_factory=list)
    rationale: str = ""
    confidence: str = "rule"          # rule / weak / delegated
    detection: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "primary": self.primary,
            "label": SCENARIOS.get(self.primary, self.primary),
            "secondary": list(self.secondary),
            "rationale": self.rationale,
            "confidence": self.confidence,
            "detection": dict(self.detection or DETECTION_PACKS.get(self.primary, {})),
        }


def route(props: dict, *, aoi_type: str | None = None) -> ScenarioRoute:
    """按候选属性/AOI 类型自动路由主情景与备选次情景。"""
    channel = str(props.get("channel") or "").lower()
    layer = str(props.get("layer") or "")
    kind = str(aoi_type or props.get("aoi_type") or "").lower()

    if channel == "river" or layer == "river_candidate" or kind == "river_sand":
        target = str(props.get("target") or "").lower()
        scenario_id = RIVER_TARGET_SCENARIOS.get(target, "S5")
        label = SCENARIOS[scenario_id]
        return ScenarioRoute(
            scenario_id, ["S3"],
            f"河道走廊三目标={target or 'unknown'}：路由 {scenario_id}（{label}），"
            "强制走双源水体平衡三目标流水线，不复用陆地 BSI",
            "delegated", DETECTION_PACKS[scenario_id])

    insar_funnel = _num(props.get("insar_funnel_contrast_mm_yr"))
    insar_ccd = bool(props.get("insar_ccd"))
    optical_weak = _num(props.get("delta_bsi")) is None
    if kind == "underground" or (
            insar_funnel is not None and insar_funnel <= -10.0 and optical_weak):
        return ScenarioRoute(
            "S2", ["S6"],
            ("AOI 为地下硐采" if kind == "underground" else
             f"局地沉降漏斗 {insar_funnel:.1f} mm/yr 且光学裸化弱")
            + "：以 InSAR 去趋势漏斗为主驱",
            "rule", DETECTION_PACKS["S2"])

    hist_years = _num(props.get("hist_bare_years"))
    reexploit = bool(props.get("reexploitation"))
    near_known = bool(props.get("near_known"))
    dist_known = _num(props.get("distance_known_m"))
    if (kind == "remining" or reexploit
            or (hist_years is not None and hist_years >= 3)
            or (near_known and dist_known is not None and dist_known <= 300)):
        reason = []
        if kind == "remining":
            reason.append("AOI 为废弃矿山治理区")
        if reexploit:
            reason.append("LandTrendr 检出复绿后再扰动")
        elif hist_years is not None and hist_years >= 3:
            reason.append(f"历史裸地 {hist_years:.0f} 年")
        if near_known and dist_known is not None and dist_known <= 300:
            reason.append(f"距已知矿点 {dist_known:.0f} m")
        return ScenarioRoute(
            "S7", ["S1"],
            "；".join(reason) + "：走老坑扩边/复采模型，解除 ndvi_drop 硬约束",
            "rule", DETECTION_PACKS["S7"])

    tpi = _num(props.get("tpi"))
    texture = _num(props.get("s1_texture_std_db"))
    if ((tpi is not None and tpi > 0 and texture is not None and texture >= 4.0)
            or kind == "tailings"):
        return ScenarioRoute(
            "S6", ["S1"],
            "正 TPI 凸起且 SAR 纹理骤增：堆场/排土场/尾矿库形态",
            "rule", DETECTION_PACKS["S6"])

    ndbi = _num(props.get("NDBI"))
    vv = _num(props.get("s1_vv_db"))
    rect = _num(props.get("rectangularity"))
    pgi = _num(props.get("d_pgi"))
    if ((rect is not None and rect >= 0.72 and ndbi is not None and ndbi >= 0.10
         and vv is not None and vv >= -8.0)
            or (layer == "greenhouse_clearing" and pgi is None)):
        return ScenarioRoute(
            "S3", ["S1"],
            "高矩形度 + 高 NDBI + SAR 强回波：优先排查彩钢瓦工棚/临时设施（需排除大棚）",
            "weak", DETECTION_PACKS["S3"])

    return ScenarioRoute(
        "S1", ["S6"],
        "默认露天采坑/采石情景（open_pit 或未检出其他专属情景）",
        "rule", DETECTION_PACKS["S1"])


__all__ = ["SCENARIOS", "DETECTION_PACKS", "ScenarioRoute", "route"]