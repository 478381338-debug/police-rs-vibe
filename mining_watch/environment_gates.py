"""气候/气象环境门控桥（方案 §3.8 第 3 条）。

把 `mining_watch/climate.py` 的日值特征正式接入 NRT、融合与河道流水线：
- 光学：逐景观测能力、湿土反照率偏置、积雪/冻融提示；
- SAR：过境前 48 h 降水与土壤湿度跃变标记（解释全区 ΔVV 抬升）；
- 河道：自动注入 rain_7d_mm 与 wind_ms（油膜 3–10 m/s 有效窗）。

只做环境解释与传感器级门控，不直接混入违法分数。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import climate

ROOT = Path(__file__).resolve().parent.parent
CLIMATE_ROOT = ROOT / "data" / "yantai_climate"
CACHE_ROOT = ROOT / "data" / "climate"


def _find_daily_csv(aoi_key: str) -> Path | None:
    for base in (CLIMATE_ROOT, CACHE_ROOT):
        candidate = base / aoi_key / "daily.csv"
        if candidate.is_file():
            return candidate
    return None


def climate_index(aoi_key: str) -> dict[str, dict[str, Any]]:
    """读取离线 climate pipeline 落盘的 daily.csv；没有数据返回空字典。"""
    path = _find_daily_csv(aoi_key)
    if path is None:
        return {}
    try:
        return climate.daily_index(climate.load_daily_csv(path))
    except Exception:
        return {}


def gates(aoi_key: str, day: Any, *,
          rain_48h_mm: float | None = None) -> dict[str, Any]:
    """返回光学/SAR/河道三个模态的环境门控；缺数据时返回 available=False。"""
    index = climate_index(aoi_key)
    if not index:
        return {"available": False, "reason": "无 Open-Meteo 日值缓存"}
    weather = climate.weather_on(index, day)
    if not weather:
        return {"available": False, "reason": f"{day} 无可用气象日值"}
    precip_3d = climate._f(weather.get("precip_3d"))
    precip_7d = climate._f(weather.get("precip_7d"))
    soil = climate._f(weather.get("soil_moisture"))
    cloud = climate._f(weather.get("cloud_cover"))
    snow = climate._f(weather.get("snow_depth_cm"))
    wind = climate._f(weather.get("wind_ms"))
    freeze = bool(weather.get("freeze_thaw"))

    rain48 = rain_48h_mm if rain_48h_mm is not None else precip_3d
    optical_flag = None
    if snow > 0:
        optical_flag = "snow_contamination"
    elif freeze:
        optical_flag = "freeze_thaw"
    elif soil >= 0.35:
        optical_flag = "wet_soil_albedo_bias"

    return {
        "available": True,
        "date": str(weather.get("date") or day)[:10],
        "optical": {
            "cloud_cover": cloud if cloud == cloud else None,
            "snow_depth_cm": snow if snow == snow else None,
            "soil_moisture": soil if soil == soil else None,
            "freeze_thaw": freeze,
            "wet_soil_bias": bool(soil == soil and soil >= 0.35),
            "flag": optical_flag,
            "note": ("湿土会拉低 BSI，需按气候回归残差订正" if optical_flag == "wet_soil_albedo_bias"
                     else ("积雪/冻融会污染光学变化" if optical_flag else "光学环境正常")),
        },
        "sar": {
            "rain_48h_mm": round(rain48, 2) if rain48 == rain48 else None,
            "soil_moisture": soil if soil == soil else None,
            "deweight": bool(rain48 == rain48 and rain48 >= 10.0),
            "note": ("过境前 48 h 降水≥10 mm：SAR ΔVV 全区抬升需降权/去混淆"
                     if rain48 == rain48 and rain48 >= 10.0 else "SAR 降雨门控正常"),
        },
        "river": {
            "rain_7d_mm": round(precip_7d, 2) if precip_7d == precip_7d else None,
            "wind_ms": round(wind, 2) if wind == wind else None,
            "rain_gate": bool(precip_7d == precip_7d and precip_7d >= 30.0),
            "oil_window_valid": bool(wind == wind and 3.0 <= wind <= 10.0),
            "note": ("暴雨后全河浑浊，抬升 C2 阈值" if precip_7d == precip_7d and precip_7d >= 30.0
                     else ("风速不在 3–10 m/s，油膜暗斑不可判" if not (wind == wind and 3.0 <= wind <= 10.0)
                           else "河道气象门控正常")),
        },
    }


def river_weather(aoi_key: str, day: Any) -> dict[str, float | None]:
    """河道流水线自动气象输入：rain_7d_mm 与 wind_ms。"""
    g = gates(aoi_key, day)
    if not g.get("available"):
        return {"rain_7d_mm": None, "wind_ms": None}
    river = g.get("river") or {}
    return {"rain_7d_mm": river.get("rain_7d_mm"),
            "wind_ms": river.get("wind_ms")}


__all__ = ["climate_index", "gates", "river_weather"]