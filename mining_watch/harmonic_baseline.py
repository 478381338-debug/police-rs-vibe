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


def predict(fit: HarmonicFit, when: Any) -> np.ndarray:
    """单景/多景预测，返回 (P,) 或 (N, P)，已还原到输入形状。"""
    t = _as_year(when, date.fromisoformat(fit.origin))
    x = design_matrix(t)
    beta = fit.beta.reshape(-1, N_TERMS)
    out = x @ beta.T
    if out.shape[0] == 1:
        return out[0].reshape(fit.shape)
    return out.reshape((out.shape[0],) + fit.shape)


def residual_z(fit: HarmonicFit, when: Any, values: np.ndarray, *,
               min_mad: float = 1e-4) -> tuple[np.ndarray, np.ndarray]:
    """在线单景物候去趋势残差 r 与标准化 z。"""
    pred = predict(fit, when).reshape(-1)
    obs = np.asarray(values, dtype="float64").reshape(-1)
    r = obs - pred
    mad = np.asarray(fit.resid_mad, dtype="float64").reshape(-1)
    denom = np.maximum(1.4826 * mad, min_mad)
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
    strong_z: float = 8.0,
) -> tuple[CusumState, dict[str, np.ndarray]]:
    """单景递推 S_t=max(0,S_{t-1}+d_t-k)，并给出确认状态。

    d 为“向上偏离”的标准化量（建议 z - z0）。单景极强突变（>=strong_z）
    可立即确认；否则需连续 >=confirm_scenes 景且首末报警跨度 >=min_span_days。
    """
    d = np.asarray(d, dtype="float64")
    if d.shape != state.s.shape:
        raise ValueError(f"CUSUM 网格形状不一致：{d.shape} vs {state.s.shape}")
    finite = np.isfinite(d)
    s_prev = state.s
    s = np.where(finite, np.maximum(0.0, s_prev + np.where(finite, d, 0.0) - k),
                 s_prev)
    alarm = finite & (s > h)
    streak = np.where(alarm, state.streak + 1, 0).astype("int16")
    ordinal = _ordinal(when)
    first = np.where((alarm & (state.first_alarm == 0)), ordinal, state.first_alarm)
    spread = np.where(alarm & (first > 0), ordinal - first, 0)
    confirmed = alarm & ((streak >= confirm_scenes) & (spread >= min_span_days)
                         | (np.where(finite, d, 0.0) >= strong_z))
    new_state = CusumState(s=s, streak=streak, first_alarm=first,
                           last_t=str(when)[:10])
    return new_state, {
        "alarm": alarm,
        "confirmed": confirmed,
        "span_days": spread.astype("float64"),
        "d": d,
    }


def _ordinal(when: Any) -> int:
    if isinstance(when, datetime):
        return when.date().toordinal()
    if isinstance(when, date):
        return when.toordinal()
    return date.fromisoformat(str(when)[:10]).toordinal()


# ---------------------------------------------------------------- 参数栅格
def write_parameter_pack(path: str | Path, fit: HarmonicFit, *,
                         crs: str, transform, dtype: str = "float32") -> Path:
    """写出 8 波段谐波参数包（6 系数 + resid_median + resid_mad）。"""
    import rasterio

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    h, w = fit.shape
    data = np.concatenate([
        fit.beta.reshape(h, w, N_TERMS).transpose(2, 0, 1),
        fit.resid_median[None, ...],
        fit.resid_mad[None, ...],
    ]).astype(dtype)
    profile = {
        "driver": "GTiff", "height": h, "width": w, "count": N_TERMS + 2,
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
    import rasterio

    with rasterio.open(path) as ds:
        data = ds.read().astype("float64")
        origin = ds.tags().get("origin")
        if not origin:
            raise ValueError(f"{path} 缺少 origin 元数据，无法在线预测")
        h, w = ds.height, ds.width
        transform = ds.transform
        crs = str(ds.crs) if ds.crs else None
    beta = data[:N_TERMS].transpose(1, 2, 0)
    return HarmonicFit(beta=beta, resid_median=data[N_TERMS],
                       resid_mad=data[N_TERMS + 1], origin=origin,
                       shape=(h, w), transform=transform, crs=crs)


__all__ = ["TERM_NAMES", "design_matrix", "HarmonicFit", "fit_harmonic",
           "predict", "residual_z", "stratified_z", "CusumState",
           "update_cusum", "write_parameter_pack", "read_parameter_pack"]