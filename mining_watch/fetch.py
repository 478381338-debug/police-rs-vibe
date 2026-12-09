"""STAC 检索与 COG 窗口读取。

只依赖标准库 + rasterio，不需要 GEE 账号。
默认数据源 Earth Search（AWS Open Data），无需签名、可直接 HTTP Range 读。

关键约束：
  - 同一 AOI 必须落在同一 MGRS 瓦片内，否则基线期与目标期网格不一致，无法做差。
    本模块按瓦片号分组，取占比最大的瓦片。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterable


def _ascii_ca_bundle() -> str | None:
    """返回 ASCII 路径的 CA 包。

    Windows 版 GDAL 用 Schannel，遇到含中文的 CA 路径直接报
    ``failed to open CA file``；而 rasterio 导入时会把
    ``GDAL_CURL_CA_BUNDLE`` 默认设为 certifi 路径（本仓库在 F:\\警务遥感，
    必然非 ASCII）。这里先复制一份到 ASCII 临时目录再交给 GDAL。
    """
    try:
        import certifi

        source = Path(certifi.where())
    except Exception:
        return None
    try:
        str(source).encode("ascii")
        return str(source)
    except UnicodeEncodeError:
        pass
    for base in (tempfile.gettempdir(), os.environ.get("TEMP"), r"C:\Windows\Temp"):
        if not base:
            continue
        try:
            str(base).encode("ascii")
        except UnicodeEncodeError:
            continue
        target = Path(base) / "zcode_certs" / "cacert.pem"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if (not target.is_file()
                    or target.stat().st_size != source.stat().st_size):
                shutil.copyfile(source, target)
            return str(target)
        except OSError:
            continue
    return None


_CA_BUNDLE = _ascii_ca_bundle()
# 必须在 import rasterio 之前落地：rasterio 只在 setdefault 时写这个变量。
if _CA_BUNDLE:
    os.environ["GDAL_CURL_CA_BUNDLE"] = _CA_BUNDLE
else:  # 无可用 CA 文件时交给 Windows 证书库
    os.environ["GDAL_CURL_CA_BUNDLE"] = ""

import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.enums import Resampling  # noqa: E402
from rasterio.transform import Affine  # noqa: E402
from rasterio.warp import transform_bounds  # noqa: E402
from rasterio.windows import from_bounds  # noqa: E402

from . import multisource  # noqa: E402

# 逻辑波段 -> 数据源里可能的 asset key（兼容 Earth Search 与 Planetary Computer）
BAND_KEYS: dict[str, tuple[str, ...]] = {
    "blue": ("blue", "B02"),
    "green": ("green", "B03"),
    "red": ("red", "B04"),
    "nir": ("nir", "B08"),
    "swir16": ("swir16", "B11"),
    "swir22": ("swir22", "B12"),
    "scl": ("scl", "SCL"),
}


GDAL_ENV = dict(
    GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
    GDAL_HTTP_MAX_RETRY="5",
    GDAL_HTTP_RETRY_DELAY="2",
    # libcurl 默认无超时，连接被对端半关时会永久阻塞
    GDAL_HTTP_TIMEOUT="45",
    GDAL_HTTP_CONNECTTIMEOUT="10",
    # 默认读块只有 16KB，跨洋链路上每块一次往返太贵
    CPL_VSIL_CURL_CHUNK_SIZE="2097152",
    VSI_CACHE="TRUE",
    VSI_CACHE_SIZE="64000000",
)

# 用于探测 GDAL 自身能否走 HTTPS 的公共 COG（小范围读一次即可）
_PROBE_COG = (
    "https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/"
    "50/S/QG/2024/8/S2B_50SQG_20240828_0_L2A/B11.tif"
)

_TUNNEL = None
_EXTRA_ENV: dict[str, str] = {}
_REWRITE = False


def _system_proxies() -> list[str]:
    """按 http(s)_proxy 环境变量、WinINet 注册表顺序取可用代理。

    注意：`urllib.request.getproxies()` 会把任何以 `_proxy` 结尾的环境变量
    当成代理（本仓的 `POLICE_TRUST_PROXY=0` 就会伪造出 `police_trust`），
    一旦命中就再也不读注册表。这里只用显式 http/https 键，并补读注册表。
    """
    found: list[str] = []
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(key)
        if value and value not in found:
            found.append(value)
    getters = []
    if hasattr(urllib.request, "getproxies_registry"):
        getters.append(urllib.request.getproxies_registry)
    getters.append(urllib.request.getproxies_environment)
    for getter in getters:
        try:
            proxies = getter()
        except Exception:
            continue
        for key in ("https", "http"):
            value = proxies.get(key)
            if not value or value == "0":
                continue
            value = value if "://" in value else f"http://{value}"
            if value not in found:
                found.append(value)
    return found


def _probe(extra: dict[str, str]) -> bool:
    import contextlib
    import io

    env = dict(GDAL_ENV)
    env.update(extra)
    env["GDAL_HTTP_TIMEOUT"] = "20"
    with contextlib.redirect_stderr(io.StringIO()):  # 屏蔽 GBK 报错的解码噪音
        try:
            with rasterio.Env(**env):
                with rasterio.open(_PROBE_COG):
                    return True
        except Exception:
            return False


def configure_transport(verbose: bool = True) -> str:
    """确认 GDAL 能读 HTTPS COG；按“代理+CA → 直连+CA → 本地隧道”降级。

    代理只对 GDAL 生效，不影响同进程的 STAC JSON 请求；隧道仅在上游仍为
    HTTPS 时兜底，数据链路始终加密。
    """
    global _TUNNEL, _REWRITE

    msg = ""
    for proxy in _system_proxies():
        if _probe({"GDAL_HTTP_PROXY": proxy, "GDAL_HTTP_CONNECTTIMEOUT": "8"}):
            _EXTRA_ENV["GDAL_HTTP_PROXY"] = proxy
            msg = f"GDAL 走代理 {proxy} 读取 HTTPS COG 正常"
            break
    if not msg:
        for key in ("GDAL_HTTP_PROXY",):
            _EXTRA_ENV.pop(key, None)
        if _probe({}):
            msg = "GDAL 直连 HTTPS 正常"
    if not msg:
        from .tunnel import HttpsTunnel

        _TUNNEL = HttpsTunnel()
        port = _TUNNEL.start()
        proxy = f"http://127.0.0.1:{port}"
        _EXTRA_ENV["CPL_CURL_PROXY"] = proxy
        # 实测本机 GDAL 忽略 CPL_CURL_PROXY，但 curl 会读 http_proxy 环境变量。
        # 只设 http_proxy：STAC 走 https，不受影响。
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = proxy
        _REWRITE = True
        msg = f"GDAL 无法直连 HTTPS，已启用本地隧道 127.0.0.1:{port}（上游仍为 HTTPS）"

    if verbose:
        print(f"[transport] {msg}")
    return msg


def _env() -> dict[str, str]:
    return {**GDAL_ENV, **_EXTRA_ENV}


def _href(href: str) -> str:
    return href.replace("https://", "http://", 1) if _REWRITE else href


# --------------------------------------------------------------------------- STAC
def rfc3339_range(dt_range: str) -> str:
    """把 '2024-06-01/2024-08-31' 补成 STAC 要求的完整 RFC3339 区间。

    Earth Search 会拒绝只到日期的写法（BadRequest: datetime value is invalid）。
    开放区间（'../2024-08-31' 或 '2024-06-01/..'）原样保留端点。
    """
    if "/" not in dt_range:
        raise ValueError(f"时间区间格式应为 start/end，收到 {dt_range!r}")

    def _fix(s: str, end: bool) -> str:
        s = s.strip()
        if s in ("..", ""):
            return ".."
        if "T" in s:
            return s if s.endswith("Z") or "+" in s[10:] else f"{s}Z"
        return s + ("T23:59:59Z" if end else "T00:00:00Z")

    a, b = dt_range.split("/", 1)
    return f"{_fix(a, False)}/{_fix(b, True)}"


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXY_OPENER = None


def _proxy_opener():
    """显式代理 opener；默认 opener 会被 `POLICE_TRUST_PROXY` 之类的变量带偏。"""
    global _PROXY_OPENER
    if _PROXY_OPENER is None:
        proxies = _system_proxies()
        if proxies:
            mapping = {"http": proxies[0], "https": proxies[0]}
            _PROXY_OPENER = urllib.request.build_opener(
                urllib.request.ProxyHandler(mapping))
        else:
            _PROXY_OPENER = _DIRECT_OPENER
    return _PROXY_OPENER


def _open_json(req: urllib.request.Request, rounds: int = 4) -> dict[str, Any]:
    """带重试的 JSON 请求。

    本机系统代理（127.0.0.1:7897）对部分域名会偶发 TLS 断连
    （SSLEOFError）。每轮先走系统代理，失败后立刻用直连再试一次。
    """
    last: Exception | None = None
    for r in range(rounds):
        for opener, label in (
            (_proxy_opener(), "proxy"),
            (_DIRECT_OPENER, "direct"),
        ):
            try:
                with opener.open(req, timeout=60) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError:
                raise
            except Exception as e:  # 网络/TLS 类错误，换通道重试
                last = e
                if r == rounds - 1 and label == "direct":
                    break
                time.sleep(1.5 * (r + 1))
    raise RuntimeError(f"STAC 请求失败（已重试 {rounds} 轮）: {last}") from last


def search_items(
    endpoint: str,
    collection: str,
    bbox: Iterable[float],
    datetime_range: str,
    max_cloud: float,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """POST /search，返回 STAC item 列表。"""
    body = {
        "collections": [collection],
        "bbox": list(bbox),
        "datetime": rfc3339_range(datetime_range),
        "limit": limit,
        "query": {"eo:cloud_cover": {"lt": max_cloud}},
    }
    req = urllib.request.Request(
        f"{endpoint.rstrip('/')}/search",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "mining-watch/0.1"},
    )
    try:
        data = _open_json(req)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"STAC 检索失败 HTTP {e.code}: {detail or e.reason}") from e

    feats = data.get("features", [])
    if not feats:
        raise RuntimeError(
            f"该区域在 {datetime_range} 无符合云量<{max_cloud}% 的影像，"
            "可放宽 max_cloud 或更换时段"
        )
    for item in feats:
        attach_scale_metadata(item)
    return feats


def attach_scale_metadata(item: dict[str, Any]) -> dict[str, Any]:
    """按产品元数据确定反射率口径，不写死 `DN*0.0001-0.1`。

    - `earthsearch:boa_offset_applied=true`：COG 已扣过 BOA_ADD_OFFSET，
      只能乘 0.0001，绝不能再减 1000；
    - Earth Search `sentinel-2-l2a` 的 COG 实际恒为已扣 offset（实测新
      S2C 产品会漏掉该 flag，DN 中位数仍在 4080–5000），按资产域名兜底；
    - PB >= 04.00 且供方未应用 offset：`(DN - 1000) / 10000`；
    - PB < 04.00 或 harmonized：`DN / 10000`；
    - 解析不到 PB 且无显式 offset：保留 unknown，读取端走兼容判断并告警。
    """
    props = item.get("properties") or {}
    applied = props.get("earthsearch:boa_offset_applied")
    pb = (props.get("s2:processing_baseline")
          or props.get("processing:version")
          or props.get("eoproduct:processing_baseline"))
    hrefs = " ".join(str(a.get("href") or "")
                     for a in (item.get("assets") or {}).values())
    sentinel_cogs = "sentinel-cogs" in hrefs or "earthsearch:s3_path" in props
    if applied is True or str(applied).lower() == "true":
        scale = multisource.scale_only_scale("earthsearch_boa_offset_applied")
    elif sentinel_cogs and str(item.get("collection") or "") in (
            "", "sentinel-2-l2a"):
        scale = multisource.scale_only_scale("earthsearch_sentinel_cogs")
    else:
        explicit = props.get("s2:boa_add_offset")
        if explicit is None:
            explicit = props.get("boa_add_offset")
        scale = multisource.boa_add_offset(pb, explicit)
    multisource.attach_scale(item, scale)
    props["_processing_baseline"] = None if pb is None else str(pb)
    props["_scale_verified"] = bool(scale.get("verified"))
    if not scale.get("verified"):
        props["_scale_source"] = scale.get("source")
    return item


def tile_of(item: dict[str, Any]) -> str:
    """提取 MGRS 瓦片号。"""
    t = item.get("properties", {}).get("s2:mgrs_tile")
    if t:
        return str(t)
    m = re.search(r"_(T?\d{2}[A-Z]{3})_", item.get("id", ""))
    return m.group(1) if m else "UNKNOWN"


def relative_orbit_of(item: dict[str, Any]) -> str | None:
    """提取相对轨道号（R089/R132），不同轨道入射角不同，不能混作基线。"""
    props = item.get("properties") or {}
    for key in ("sat:relative_orbit", "s2:relative_orbit", "relative_orbit",
                "relativeOrbitNumber"):
        value = props.get(key)
        if value not in (None, ""):
            return str(int(value)) if str(value).isdigit() else str(value)
    text = " ".join(str(props.get(key) or "") for key in
                    ("s2:product_uri", "s2:tile_id", "id"))
    match = re.search(r"[_-]R(\d{3})[_-]", text)
    return match.group(1) if match else None


def _item_bbox(item: dict[str, Any]) -> list[float] | None:
    # 优先用真实成像多边形；STAC 顶层 bbox 常是名义瓦片范围，会高估覆盖。
    geometry = item.get("geometry") or {}
    coords = geometry.get("coordinates")
    if coords:
        xs: list[float] = []
        ys: list[float] = []
        stack = [coords]
        while stack:
            value = stack.pop()
            if isinstance(value, (list, tuple)) and len(value) == 2 \
                    and all(isinstance(v, (int, float)) for v in value):
                xs.append(float(value[0]))
                ys.append(float(value[1]))
            elif isinstance(value, (list, tuple)):
                stack.extend(value)
        if xs:
            return [min(xs), min(ys), max(xs), max(ys)]
    bbox = item.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        return [float(v) for v in bbox[:4]]
    return None


def overlap_fraction(item: dict[str, Any], bbox: Iterable[float]) -> float:
    """景 bbox 覆盖 AOI bbox 的面积比例；用于剔除只压住一条边的空景。"""
    item_bbox = _item_bbox(item)
    if item_bbox is None:
        return 0.0
    west, south, east, north = list(bbox)[:4]
    left, bottom = max(west, item_bbox[0]), max(south, item_bbox[1])
    right, top = min(east, item_bbox[2]), min(north, item_bbox[3])
    if left >= right or bottom >= top:
        return 0.0
    aoi_area = max((east - west) * (north - south), 1e-12)
    return (right - left) * (top - bottom) / aoi_area


def pick_scenes(items: list[dict[str, Any]], max_scenes: int,
                reference: dict[str, Any] | None = None,
                bbox: Iterable[float] | None = None,
                min_overlap: float = 0.6) -> list[dict[str, Any]]:
    """选同一瓦片、云量最低、日期互不相同的若干景。

    bbox 给定时先剔除景 bbox 覆盖 AOI < min_overlap 的轨道边缘空景
    （否则会选到只压住一条边、SCL 几乎全 0 的“0% 云”景）。
    reference 给定时优先同瓦片 + 同相对轨道，逐级放宽到同瓦片、最后全局。
    """
    if not items:
        raise RuntimeError("无可用影像")

    if bbox is not None:
        full = [item for item in items
                if overlap_fraction(item, bbox) >= float(min_overlap)]
        if full:
            items = full

    pools: list[list[dict[str, Any]]] = []
    if reference is not None:
        ref_tile = tile_of(reference)
        ref_orbit = relative_orbit_of(reference)
        same_tile = [i for i in items if tile_of(i) == ref_tile]
        same_orbit = [i for i in same_tile
                      if ref_orbit is None or relative_orbit_of(i) == ref_orbit]
        pools.extend([same_orbit, same_tile])
    tile = Counter(tile_of(i) for i in items).most_common(1)[0][0]
    pools.append([i for i in items if tile_of(i) == tile])
    pools.append(list(items))

    picked: list[dict[str, Any]] = []
    for pool in pools:
        if not pool:
            continue
        same = sorted(pool, key=lambda i: (
            i["properties"].get("eo:cloud_cover", 100), i["id"]))
        seen_dates: set[str] = set()
        for it in same:
            d = (it["properties"].get("datetime") or "")[:10]
            if d in seen_dates:
                continue
            seen_dates.add(d)
            picked.append(it)
            if len(picked) >= max_scenes:
                break
        if picked:
            return picked

    raise RuntimeError(f"瓦片 {tile} 内无可用影像")


def asset_href(item: dict[str, Any], band: str) -> str:
    for key in BAND_KEYS[band]:
        a = item.get("assets", {}).get(key)
        if a and a.get("href"):
            return a["href"]
    raise KeyError(f"影像 {item.get('id')} 缺少波段 {band}")


# ------------------------------------------------------------------------ 读取
def _window_for(src: rasterio.DatasetReader, bbox: Iterable[float]):
    left, bottom, right, top = transform_bounds(
        "EPSG:4326", src.crs, *bbox, densify_pts=21
    )
    sb = src.bounds
    l, r = max(left, sb.left), min(right, sb.right)
    b, t = max(bottom, sb.bottom), min(top, sb.top)
    if l >= r or b >= t:
        raise RuntimeError(
            f"AOI 与影像范围无交集（来源 {src.name[:60]}...），请缩小 AOI 或换瓦片"
        )
    win = from_bounds(l, b, r, t, transform=src.transform)
    return win.round_offsets().round_lengths()


def _grid_for(
    bbox: Iterable[float], crs: Any, resolution: float
) -> tuple[Affine, int, int]:
    """由 AOI 经纬度框推导输出网格：等分辨率、北向上、左上角对齐。

    所有期次、所有波段都套用这一个网格，跨 MGRS 瓦片/UTM 带也能逐像元相减。
    """
    left, bottom, right, top = transform_bounds(
        "EPSG:4326", crs, *bbox, densify_pts=21
    )
    res = float(resolution)
    W = max(1, int(round((right - left) / res)))
    H = max(1, int(round((top - bottom) / res)))
    return Affine(res, 0.0, left, 0.0, -res, top), H, W


def _read_band(
    item: dict[str, Any],
    band: str,
    bbox: Iterable[float],
    grid: tuple[Any, Any, int, int],
    attempts: int = 3,
) -> np.ndarray:
    """读单景单波段的一个窗口，输出对齐到统一网格。

    先按原生分辨率读出，把 nodata/0 转为 NaN 再做面积加权/双线性重采样；
    否则边缘零值会混入邻近像元、DN=0 逃过 `arr == nodata` 检查。
    跨洋链路上偶发连接中断/分片截断，重开数据集重试比整批失败划算。
    """
    from rasterio.warp import reproject

    crs, transform, H, W = grid
    last: Exception | None = None
    arr = None
    for attempt in range(attempts):
        try:
            with rasterio.Env(**_env()):
                with rasterio.open(_href(asset_href(item, band))) as src:
                    win = _window_for(src, bbox)
                    src_transform = src.window_transform(win)
                    src_crs = src.crs
                    nodata = src.nodata
                    # 离散分类码只允许 nearest；10 m→20 m 降尺度用 average
                    # 做面积加权，避免 bilinear 混叠；升尺度才用 bilinear。
                    if band == "scl":
                        resampling = Resampling.nearest
                    elif win.height > H or win.width > W:
                        resampling = Resampling.average
                    else:
                        resampling = Resampling.bilinear
                    # 目标网格比原生粗时，直接按 out_shape 抽稀读取：GDAL 会走
                    # COG 内部 overview，只下采样所需的块（10 m→20 m 省约 3/4 流量）。
                    try:
                        src_res = abs(float(src.res[0]))
                    except Exception:
                        src_res = 0.0
                    target_res = abs(float(transform.a)) if transform is not None else 0.0
                    out_h = out_w = None
                    if src_res and target_res and target_res > src_res * 1.2:
                        out_h = max(1, int(round(win.height * src_res / target_res)))
                        out_w = max(1, int(round(win.width * src_res / target_res)))
                        src_transform = src.window_transform(win) * Affine.scale(
                            win.width / out_w, win.height / out_h)
                    if out_h is not None:
                        native = src.read(
                            1, window=win, out_shape=(out_h, out_w),
                            resampling=(Resampling.nearest if band == "scl"
                                        else Resampling.average),
                        ).astype("float32")
                    else:
                        native = src.read(1, window=win).astype("float32")
            if band == "scl":
                valid_code = native != 0
                if nodata is not None:
                    valid_code &= native != nodata
                native = np.where(valid_code, native, 0.0)
                dst = np.zeros((H, W), dtype="float32")
                reproject(
                    source=native, destination=dst,
                    src_transform=src_transform, src_crs=src_crs,
                    dst_transform=transform, dst_crs=crs,
                    src_nodata=0, dst_nodata=0,
                    resampling=Resampling.nearest,
                )
                arr = dst
            else:
                native = np.where(native == 0, np.nan, native)
                if nodata is not None:
                    native = np.where(native == nodata, np.nan, native)
                native = _apply_reflectance_scale(native, item)
                dst = np.full((H, W), np.nan, dtype="float32")
                reproject(
                    source=native, destination=dst,
                    src_transform=src_transform, src_crs=src_crs,
                    dst_transform=transform, dst_crs=crs,
                    src_nodata=np.nan, dst_nodata=np.nan,
                    resampling=resampling,
                )
                arr = dst
            break
        except Exception as exc:  # 网络类错误：退避后重试
            last = exc
            if attempt == attempts - 1:
                raise
            time.sleep(2.0 * (attempt + 1))
    else:  # pragma: no cover
        raise last if last else RuntimeError("read failed")
    return arr


def _apply_reflectance_scale(arr: np.ndarray, item: dict[str, Any]) -> np.ndarray:
    """按 item 元数据换算反射率，并做负值/越界物理保护。

    CDSE/MPC/Earth Search 的非对齐基线必须先减 BOA_ADD_OFFSET（PB>=04.00
    时为 -1000），但 Earth Search 已在 COG 内应用过 offset
    （`earthsearch:boa_offset_applied=true`），此时只能乘尺度。统一写法会把
    蓝/红波段压出大量负值，进而让 BSI/NDVI 分母趋零爆炸。元数据缺失时保留
    “是否像 DN”的兼容判断，并由调用方记录 scale_source=unknown。
    """
    props = item.get("properties") or {}
    mode = props.get("_scale_mode")
    if mode in ("boa_offset", "harmonized", "scale_only"):
        return multisource.apply_boa_scale(arr, props)
    finite = arr[np.isfinite(arr)]
    if not finite.size:
        return arr
    looks_dn = np.nanpercentile(finite, 99) > 1.5
    if not looks_dn:
        return multisource.sanitize_reflectance(arr)
    # 旧数据/未知产品：保持历史行为，只做 /10000，并在属性里标注未核实。
    props["_scale_source"] = props.get("_scale_source") or "unknown_legacy_div10000"
    props["_scale_verified"] = False
    return multisource.sanitize_reflectance(arr / 10000.0)


def read_stack(
    items: list[dict[str, Any]],
    bbox: Iterable[float],
    resolution: int = 20,
    grid: tuple[Any, Any, int, int] | None = None,
    workers: int = 2,
    bands: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """按统一网格读取多期多波段（波段级并发预取）。

    grid=(crs, transform, H, W) 可强制沿用既有网格——基线与目标期若落在
    不同 MGRS 瓦片，用同一 grid 读取即可保证逐像元可比。
    bands 可只读子集（如仅 SCL 做晴空/有效率筛选）。

    返回：
        bands: {band: ndarray(n_dates, H, W) float32}，已归一化为反射率
        dates: list[str]
        transform, crs, shape
    """
    bands = tuple(bands) if bands else (
        "blue", "green", "red", "nir", "swir16", "swir22", "scl")

    if grid is None:
        probe = "swir16" if "swir16" in bands else bands[0]
        with rasterio.Env(**_env()):
            with rasterio.open(_href(asset_href(items[0], probe))) as src:
                transform, H, W = _grid_for(bbox, src.crs, resolution)
                crs = src.crs
        print(f"[read] 网格 {W}x{H} @{resolution}m {crs}", flush=True)
    else:
        crs, transform, H, W = grid
        if isinstance(transform, (tuple, list)):
            transform = Affine(*transform[:6])
    grid = (crs, transform, H, W)

    jobs = [(i, band) for i in range(len(items)) for band in bands]
    out: dict[tuple[int, str], np.ndarray] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_read_band, items[i], band, bbox, grid): (i, band)
            for i, band in jobs
        }
        for fut in as_completed(futures):
            key = futures[fut]
            out[key] = fut.result()
            done += 1
            print(f"[read] {done}/{len(jobs)} {key[1]} 景{key[0] + 1}", flush=True)

    stacks = {b: [out[(i, b)] for i in range(len(items))] for b in bands}

    return {
        "bands": {b: np.stack(v) if v else np.empty((0, H, W), "float32") for b, v in stacks.items()},
        "dates": [(it["properties"].get("datetime") or "")[:10] for it in items],
        "clouds": [float(it["properties"].get("eo:cloud_cover", -1)) for it in items],
        "ids": [it["id"] for it in items],
        "transform": transform,
        "crs": crs,
        "shape": (H, W),
        "resolution": resolution,
    }


# 放在文件末尾：CDSE 取数器复用本模块的 STAC/读取函数，延迟导入避免循环。
from .cdse_fetch import (  # noqa: E402
    CDSEFetcher,
    cdse_fetcher_from_env,
    group_s1_orbits,
)
