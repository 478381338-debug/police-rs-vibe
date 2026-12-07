"""陆地变化候选阈值的唯一权威读取入口。

权威文件是仓库根目录 `config_land_thresholds.json`。GEE Code Editor 包
（`scripts/gee/code_editor_yantai_bundle.js`）无法读取本地文件，因此它内联
同一组数值；`tests/test_land_threshold_consistency.py` 会逐项比对 JSON 与
JS 常量，任何漂移都会让测试失败。

本模块只做读取与结构校验，不定义第二份默认值——缺失字段直接报错，避免
“代码里悄悄退回旧阈值”再次发生。
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config_land_thresholds.json"

# 必须存在且被 GEE/矢量化和测试共同使用的字段。
REQUIRED_FIELDS = (
    "pixel_size_m", "r_bsi_min", "bsi_min", "d_ndvi_max", "alarm_min",
    "span_min_days", "min_pixels", "min_area_m2", "closing_kernel",
    "cs_cdf_min", "land_scl", "river_scl", "land_mndwi_max", "z_bsi_min",
    "baseline_start", "baseline_end", "target_start",
)


@lru_cache(maxsize=1)
def load(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else CONFIG_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    missing = [key for key in REQUIRED_FIELDS if key not in data]
    if missing:
        raise ValueError(f"{target} 缺少字段：{missing}")
    # 面积与像元数必须数学自洽，否则拒绝加载。
    expected = float(data["min_pixels"]) * float(data["pixel_size_m"]) ** 2
    if abs(float(data["min_area_m2"]) - expected) > 1e-6:
        raise ValueError(
            f"min_area_m2={data['min_area_m2']} 与 "
            f"min_pixels*pixel_size_m^2={expected} 不一致")
    return data


def value(key: str) -> Any:
    return load()[key]