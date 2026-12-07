"""K=2 双频 Huber 谐波基线 + 在线单景残差 + 分层稳健 Z + 增量 CUSUM。

方案 §3.1/§3.2：
- 对每个像元在基线期拟合
  y(t) = b0 + b1*t + a1*cos(2πt) + b1s*sin(2πt) + a2*cos(4πt) + b2s*sin(4πt)
  同时用于 BSI/NDVI/NBR；t 以年为单位（自 origin 起算）。
- 用 Huber IRLS + 轻量岭正则抵抗薄云/短时翻耕；
- 参数栅格仅 8 波段（6 系数 + resid_median + resid_mad），每 AOI 数 MB；
- 在线单景到达即算物候去趋势残差，不再“单景配单景”；
- 分层稳健 Z 按地形/基底分区计算背景中位数与 MAD；
- 增量 CUSUM 状态持久化，跨景持续确认后才升格强信号。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import numpy as np

TERM_NAMES = ("b0", "b1", "cos1", "sin1", "cos2", "sin2")
N_TERMS = len(TERM_NAMES)
TWO_PI = 2.0 * np.pi


def _as_year(value: Any, origin: date) -> np.ndarray | float:
    """日期/年份 → 自 origin 起的年数（可为标量或数组）。"""
    if isinstance(value, (int, float, np.floating, np.integer)):
        return (float(value) - origin.year) / 1.0
    out = []
    for item in np.atleast_1d(value):
        if isinstance(item, (datetime, date)):
            d = item.date() if isinstance(item, datetime) else item
        else:
            d = date.fromisoformat(str(item)[:10])
        out.append((d - origin).days / 365.25)
    arr = np.asarray(out, dtype="float64")
    return float(arr[0]) if np.isscalar(value) or arr.size == 1 else arr


def design_matrix(t: Any) -> np.ndarray:
    """返回 (N, 6) 设计矩阵；t 为年数。"""
    t = np.atleast_1d(np.asarray(t, dtype="float64"))
    angle = TWO_PI * t
    return np.column_stack([
        np.ones_like(t), t,
        np.cos(angle), np.sin(angle),
        np.cos(2 * angle), np.sin(2 * angle),
    ])


@dataclass
class HarmonicFit:
    beta: np.ndarray            # (H, W, 6) 或 (P, 6)
    resid_median: np.ndarray    # (H, W) 或 (P,)
    resid_mad: np.ndarray
    origin: str
    shape: tuple[int, ...] = field(default_factory=tuple)
    transform: Any = None       # 参数包栅格仿射；在线对齐时使用
    crs: str | None = None
    n_obs: np.ndarray | None = None   # 可选第 9 波段：基线有效观测数

    def projected(self, t: Any) -> np.ndarray:
        """按时间预测；返回 (N, H, W) 或 (N, P)。"""
        x = design_matrix(t)
        beta = self.beta.reshape(-1, N_TERMS)
        return (x @ beta.T)


def fit_harmonic(
    series: np.ndarray,
    times: Iterable[Any],
    *,
    origin: date | None = None,
    huber_k: float = 1.345,
    ridge: float = 1e-3,
    max_iter: int = 30,
    min_obs: int = 6,
    tol: float = 1e-6,
) -> HarmonicFit:
    """逐像元 K=2 Huber IRLS 拟合。

    series: (T, H, W) 或 (T, P)；times: 长度 T 的日期字符串/date。
    """
    y = np.asarray(series, dtype="float64")
    if y.ndim == 1:
        y = y[:, None]
    flat = y.reshape(y.shape[0], -1)
    n, p = flat.shape
    if origin is None:
        parsed = [date.fromisoformat(str(t)[:10]) if not isinstance(t, date)
                  else t for t in times]
        origin = min(parsed)
    t = np.asarray(_as_year(list(times), origin), dtype="float64")
    if t.ndim == 0:
        t = np.full(n, float(t))
    x = design_matrix(t)                      # (n, 6)
    valid = np.isfinite(flat)
    weights = valid.astype("float64")

    # 初值：普通最小二乘（逐像元批量）。
    xtx = x.T @ x + ridge * np.eye(N_TERMS)
    beta = np.linalg.solve(xtx, x.T @ np.nan_to_num(flat))   # (6, p)
    beta = beta.T                                             # (p, 6)
    resid = flat - x @ beta.T
    scale = _robust_scale(resid, valid)

    for _ in range(max_iter):
        u = np.abs(resid) / np.maximum(scale, 1e-6)
        w = np.where(u <= huber_k, 1.0, huber_k / np.maximum(u, 1e-6))
        w = np.where(valid, w, 0.0)
        a = np.einsum("ni,nj,np->pij", x, x, w) + ridge * np.eye(N_TERMS)
        b = np.einsum("ni,np->pi", x, w * flat)
        try:
            new_beta = np.linalg.solve(a, b[..., None])[..., 0]
        except np.linalg.LinAlgError:
            new_beta = beta
        new_resid = flat - x @ new_beta.T
        new_scale = _robust_scale(new_resid, valid)
        delta = np.nanmax(np.abs(new_beta - beta)) if beta.size else 0.0
        beta, resid, scale = new_beta, new_resid, new_scale
        if delta < tol:
            break

    enough = valid.sum(axis=0) >= min_obs
    beta = np.where(enough[:, None], beta, np.nan)
    resid_median = _nanmedian(resid)
    resid_mad = _nanmedian(np.abs(resid - resid_median))
    out_shape = y.shape[1:] if y.ndim > 1 else (1,)
    return HarmonicFit(
        beta=beta.reshape(*out_shape, N_TERMS) if out_shape else beta,
        resid_median=resid_median.reshape(out_shape),
        resid_mad=resid_mad.reshape(out_shape),
        origin=origin.isoformat(),
        shape=out_shape,
    )


def _nanmedian(a: np.ndarray) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return np.nanmedian(a, axis=0)


def _robust_scale(resid: np.ndarray, valid: np.ndarray) -> np.ndarray:
    med = _nanmedian(resid)
    mad = _nanmedian(np.abs(resid - med))
    scale = 1.4826 * mad
    # MAD=0 的稳定区退回标准差，仍为 0 时给极小值避免除零。
    std = np.nanstd(np.where(valid, resid, np.nan), axis=0)
    scale = np.where(scale > 1e-9, scale, std)
    return np.where(scale > 1e-9, scale, 1e-9)


def predict(fit: HarmonicFit, when: Any, *,
            trend_mode: str = "raw",
            trend_end: str | date | None = None) -> np.ndarray:
    """单景/多景预测，返回 (P,) 或 (N, P)，已还原到输入形状。

    trend_mode:
      - raw：保留 b1*t 线性外推（旧行为）；
      - clamp：b1 只外推到 trend_end，季节项仍按 when 计算；
      - zero：强制 b1=0，消除 3 年短基线向 2025 外推的漂移。
    """
    origin = date.fromisoformat(fit.origin)
    t = _as_year(when, origin)
    x = design_matrix(t)
    mode = str(trend_mode or "raw").lower()
    if mode in ("zero", "none", "off"):
        x[:, 1] = 0.0
    elif mode in ("clamp", "clamp_trend", "clamp_2024_12_31"):
        end = trend_end or "2024-12-31"
        t_max = _as_year(end, origin)
        t_arr = np.atleast_1d(np.asarray(t, dtype="float64"))
        x[:, 1] = np.minimum(t_arr, float(t_max))
    beta = fit.beta.reshape(-1, N_TERMS)
    out = x @ beta.T
    if out.shape[0] == 1:
        return out[0].reshape(fit.shape)
    return out.reshape((out.shape[0],) + fit.shape)


def _mad_vector(fit: HarmonicFit) -> np.ndarray:
    return np.asarray(fit.resid_mad, dtype="float64").reshape(-1)


def background_mad(fit: HarmonicFit, valid: np.ndarray | None = None) -> float:
    """有效像元 resid_mad 的中位数；用于经验贝叶斯收缩的背景尺度。"""
    mad = _mad_vector(fit)
    mask = np.isfinite(mad) & (mad > 0)
    if valid is not None:
        v = np.asarray(valid, dtype=bool).reshape(-1)
        if v.size == mask.size:
            mask = mask & v
    return float(np.median(mad[mask])) if mask.any() else 0.0


def mad_percentile(fit: HarmonicFit, q: float = 75.0,
                   valid: np.ndarray | None = None) -> float | None:
    """有效像元 resid_mad 的分位数；无有效像元时返回 None。"""
    mad = _mad_vector(fit)
    mask = np.isfinite(mad) & (mad > 0)
    if valid is not None:
        v = np.asarray(valid, dtype=bool).reshape(-1)
        if v.size == mask.size:
            mask = mask & v
    if not mask.any():
        return None
    return float(np.percentile(mad[mask], float(q)))


def residual_scale(fit: HarmonicFit, min_mad: float = 0.025, *,
                   shrink_alpha: float = 0.0,
                   bg_mad: float | np.ndarray | None = None,
                   max_mad: float | np.ndarray | None = None) -> np.ndarray:
    """逐像元残差尺度，可选经验贝叶斯收缩。

    σ_px = 1.4826·resid_mad；σ_eff = sqrt((1-α)σ_px² + ασ_bg²)，
    α=0 时与旧行为完全一致。max_mad 以 MAD 计（内部乘 1.4826 封顶），
    用于抑制活跃矿点自身历史扰动造成的分母膨胀（基线方差自污染）。
    """
    mad = _mad_vector(fit)
    scale_px = 1.4826 * mad
    alpha = float(np.clip(shrink_alpha, 0.0, 1.0))
    if alpha > 0:
        if bg_mad is None:
            bg = background_mad(fit)
        else:
            bg = np.asarray(bg_mad, dtype="float64")
        scale_bg = 1.4826 * bg
        scale = np.sqrt((1.0 - alpha) * scale_px ** 2
                        + alpha * np.asarray(scale_bg) ** 2)
    else:
        scale = scale_px
    scale = np.maximum(scale, float(min_mad))
    if max_mad is not None:
        cap = 1.4826 * np.asarray(max_mad, dtype="float64")
        scale = np.minimum(scale, np.maximum(cap, float(min_mad)))
    return np.maximum(scale, float(min_mad))


def residual_z(fit: HarmonicFit, when: Any, values: np.ndarray, *,
               min_mad: float = 0.025,
               shrink_alpha: float = 0.0,
               bg_mad: float | np.ndarray | None = None,
               max_mad: float | np.ndarray | None = None,
               trend_mode: str = "raw",
               trend_end: str | date | None = None) -> tuple[np.ndarray, np.ndarray]:
    """在线单景物候去趋势残差 r 与标准化 z。

    min_mad 默认 0.025（对应尺度下限 0.025）：旧值 1e-4 会让低波动像元
    分母趋零，把薄云边缘放大成上万 sigma。shrink_alpha/bg_mad/max_mad
    为经验贝叶斯收缩参数；默认 0/None 时保持旧行为。
    """
    pred = predict(fit, when, trend_mode=trend_mode,
                   trend_end=trend_end).reshape(-1)
    obs = np.asarray(values, dtype="float64").reshape(-1)
    r = obs - pred
    denom = residual_scale(fit, min_mad=min_mad, shrink_alpha=shrink_alpha,
                           bg_mad=bg_mad, max_mad=max_mad)
    z = (r - np.asarray(fit.resid_median).reshape(-1)) / denom
    return r.reshape(np.shape(values)), z.reshape(np.shape(values))


def stratified_z(
    values: np.ndarray,
    strata: np.ndarray,
    valid: np.ndarray | None = None,
    *,
    min_pixels: int = 50,
) -> np.ndarray:
    """按地形×基底分区计算背景中位数/MAD，避免整幅图共用一套 Z。

    strata 为整数分区编号；分区像元数不足 min_pixels 时回退全图统计。
    """
    v = np.asarray(values, dtype="float64")
    s = np.asarray(strata)
    vmask = np.isfinite(v) if valid is None else (np.asarray(valid) & np.isfinite(v))
    out = np.full(v.shape, np.nan, dtype="float64")
    global_med = np.nanmedian(v[vmask]) if vmask.any() else np.nan
    global_mad = np.nanmedian(np.abs(v[vmask] - global_med)) if vmask.any() else np.nan
    for sid in np.unique(s[vmask]):
        sel = vmask & (s == sid)
        if int(sel.sum()) < min_pixels:
            med, mad = global_med, global_mad
        else:
            med = np.nanmedian(v[sel])
            mad = np.nanmedian(np.abs(v[sel] - med))
        scale = max(1.4826 * mad, 1e-4)
        out[sel] = (v[sel] - med) / scale
    if vmask.any():
        fallback = np.maximum(1.4826 * global_mad, 1e-4)
        out[vmask & ~np.isfinite(out)] = ((v[vmask & ~np.isfinite(out)] - global_med)
                                          / fallback)
    return out


@dataclass
class CusumState:
    s: np.ndarray
    streak: np.ndarray
    first_alarm: np.ndarray     # 0 表示未报警；否则为 date.toordinal()
    last_t: str | None = None

    @classmethod
    def initialize(cls, shape: tuple[int, int]) -> "CusumState":
        return cls(s=np.zeros(shape, dtype="float64"),
                   streak=np.zeros(shape, dtype="int16"),
                   first_alarm=np.zeros(shape, dtype="int64"))

    @classmethod
    def load(cls, path: str | Path, shape: tuple[int, int] | None = None) -> "CusumState":
        p = Path(path)
        if not p.is_file():
            if shape is None:
                raise FileNotFoundError(p)
            return cls.initialize(shape)
        with np.load(p, allow_pickle=False) as data:
            return cls(s=np.asarray(data["s"], dtype="float64"),
                       streak=np.asarray(data["streak"], dtype="int16"),
                       first_alarm=np.asarray(data["first_alarm"], dtype="int64"),
                       last_t=str(data["last_t"]) if "last_t" in data else None)

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(p, s=self.s, streak=self.streak,
                            first_alarm=self.first_alarm,
                            last_t=str(self.last_t or ""))


def update_cusum(
    state: CusumState,
    d: np.ndarray,
    *,
    when: Any,
    k: float = 0.5,
    h: float = 5.0,
    confirm_scenes: int = 2,
    min_span_days: int = 15,
    strong_z: float | None = 8.0,
    d_clip: float | None = 10.0,
) -> tuple[CusumState, dict[str, np.ndarray]]:
    """单景递推 S_t=max(0,S_{t-1}+d_t-k)，并给出确认状态。

    d 为“向上偏离”的标准化量（建议 z - z0）。单景极强突变（>=strong_z）
    可立即确认；strong_z=None 时关闭单景硬穿，必须连续 >=confirm_scenes 景
    且首末报警跨度 >=min_span_days。d 先限幅，避免单景异常把 S 顶到不可衰减。
    """
    d = np.asarray(d, dtype="float64")
    if d.shape != state.s.shape:
        raise ValueError(f"CUSUM 网格形状不一致：{d.shape} vs {state.s.shape}")
    finite = np.isfinite(d)
    d_eff = np.where(finite, d, 0.0)
    if d_clip is not None:
        d_eff = np.clip(d_eff, -float(d_clip), float(d_clip))
    s_prev = state.s
    s = np.where(finite, np.maximum(0.0, s_prev + d_eff - k), s_prev)
    alarm = finite & (s > h)
    # 三态：有效且报警 -> streak+1；有效且退出报警 -> streak/first 归 0；
    # 无效（云掩膜/缺测）-> 保持上一状态，避免单景云遮挡打断真实持续扰动。
    streak = np.where(
        finite, np.where(alarm, state.streak + 1, 0), state.streak
    ).astype("int16")
    ordinal = _ordinal(when)
    first = np.where(
        finite,
        np.where(alarm,
                 np.where(state.first_alarm == 0, ordinal, state.first_alarm),
                 0),
        state.first_alarm,
    )
    spread = np.where(alarm & (first > 0), ordinal - first, 0)
    if strong_z is None:
        strong = np.zeros(d.shape, dtype=bool)
    else:
        strong = finite & (d_eff >= float(strong_z))
    confirmed = alarm & (((streak >= confirm_scenes) & (spread >= min_span_days))
                         | strong)
    new_state = CusumState(s=s, streak=streak, first_alarm=first,
                           last_t=str(when)[:10])
    return new_state, {
        "alarm": alarm,
        "confirmed": confirmed,
        "span_days": spread.astype("float64"),
        "d": d_eff,
    }


def _ordinal(when: Any) -> int:
    if isinstance(when, datetime):
        return when.date().toordinal()
    if isinstance(when, date):
        return when.toordinal()
    return date.fromisoformat(str(when)[:10]).toordinal()


# ---------------------------------------------------------------- 参数栅格
def write_parameter_pack(path: str | Path, fit: HarmonicFit, *,
                         crs: str, transform, dtype: str = "float32",
                         include_n_obs: bool = False) -> Path:
    """写出谐波参数包（默认 6 系数 + resid_median + resid_mad，共 8 波段）。

    include_n_obs=True 且 fit.n_obs 存在时追加第 9 波段（基线有效观测数）。
    """
    import rasterio

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    h, w = fit.shape
    layers = [
        fit.beta.reshape(h, w, N_TERMS).transpose(2, 0, 1),
        fit.resid_median[None, ...],
        fit.resid_mad[None, ...],
    ]
    if include_n_obs and fit.n_obs is not None:
        layers.append(np.asarray(fit.n_obs).reshape(1, h, w))
    data = np.concatenate(layers).astype(dtype)
    profile = {
        "driver": "GTiff", "height": h, "width": w, "count": data.shape[0],
        "dtype": dtype, "crs": crs, "transform": transform, "nodata": np.nan,
        "compress": "deflate",
    }
    with rasterio.open(p, "w", **profile) as ds:
        ds.write(data)
        ds.update_tags(origin=fit.origin, terms=json.dumps(TERM_NAMES),
                       model="K2-Huber-harmonic")
    fit.transform = transform
    fit.crs = str(crs)
    return p


def read_parameter_pack(path: str | Path) -> HarmonicFit:
    """读参数包；兼容 8 波段（6 项）、9 波段（6 项+n_obs）和 7 波段（5 项）。

    GEE 新版导出为 5 项稳健回归（b1 槽位写 0、第 9 波段 n_obs）；旧版为 6 项
    OLS。两种都能预测，绝不静默把 5 项当 6 项错位。
    """
    import rasterio

    with rasterio.open(path) as ds:
        data = ds.read().astype("float64")
        origin = ds.tags().get("origin")
        if not origin:
            raise ValueError(f"{path} 缺少 origin 元数据，无法在线预测")
        h, w = ds.height, ds.width
        transform = ds.transform
        crs = str(ds.crs) if ds.crs else None
        count = ds.count
    n_obs = None
    if count == 7:
        five = data[:5]
        beta = np.zeros((N_TERMS, h, w), dtype="float64")
        beta[0] = five[0]
        beta[2:] = five[1:]
        resid_median = data[5]
        resid_mad = data[6]
    elif count in (8, 9):
        beta = data[:N_TERMS]
        resid_median = data[N_TERMS]
        resid_mad = data[N_TERMS + 1]
        if count == 9:
            n_obs = data[N_TERMS + 2]
    else:
        raise ValueError(f"{path} 波段数 {count} 不受支持（应为 7/8/9）")
    return HarmonicFit(beta=beta.transpose(1, 2, 0), resid_median=resid_median,
                       resid_mad=resid_mad, origin=origin,
                       shape=(h, w), transform=transform, crs=crs, n_obs=n_obs)


__all__ = ["TERM_NAMES", "design_matrix", "HarmonicFit", "fit_harmonic",
           "predict", "residual_scale", "residual_z", "background_mad",
           "mad_percentile", "stratified_z", "CusumState",
           "update_cusum", "write_parameter_pack", "read_parameter_pack"]