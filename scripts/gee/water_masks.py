"""陆地水体掩膜（v4）：JRC 常年水体 + 2022–2024 基线水体频率。

只给陆地通道使用；河道 `river_scl` 与河道采砂/水色异常逻辑不套用本掩膜。
阈值唯一权威表仍是 `config_land_thresholds.json`（经
`scripts.gee.gee_common.THRESHOLDS` 读取），本模块不保留第二份默认值。
"""
from __future__ import annotations

from . import gee_common


def hist_water_mask(ee, thresholds: dict | None = None):
    """JRC occurrence >= water_occurrence_max，外扩 1 px 覆盖消落带。"""
    th = thresholds or gee_common.THRESHOLDS
    occurrence = (ee.Image(gee_common.COLLECTIONS["jrc_water"])
                  .select("occurrence").unmask(0))
    return occurrence.gte(th["water_occurrence_max"]).focal_max(1)


def baseline_water_frac(ee, collection, *, cs_property: str | None = None,
                        thresholds: dict | None = None):
    """2022–2024 无云像元中 SCL=6 或 MNDWI>0 的占比；掩膜水体前计算。"""
    th = thresholds or gee_common.THRESHOLDS
    scale = gee_common.SCALE

    def is_water(image):
        if cs_property:
            clear = (ee.Image(image.get(cs_property)).select("cs_cdf")
                     .gte(th["cloud_score_cdf"]))
        else:
            clear = image.select("cs_cdf").gte(th["cloud_score_cdf"])
        mndwi = image.expression(
            "(B3 - B11) / (B3 + B11)",
            {"B3": image.select("B3").multiply(scale),
             "B11": image.select("B11").multiply(scale)},
        )
        water = (image.select("SCL").eq(6)
                 .Or(mndwi.gt(th["land_mndwi_max"])))
        return water.toFloat().updateMask(clear).rename("is_water")

    return collection.map(is_water).mean().unmask(0).rename("base_water_frac")


def not_water_body(ee, baseline_collection, *, cs_property: str | None = None,
                   thresholds: dict | None = None):
    """陆地可保留像元：非 JRC 常年水体且基线水体频率未超限。"""
    th = thresholds or gee_common.THRESHOLDS
    hist = hist_water_mask(ee, th)
    base = baseline_water_frac(
        ee, baseline_collection, cs_property=cs_property, thresholds=th)
    return hist.Not().And(base.lt(th["baseline_water_frac_max"]))