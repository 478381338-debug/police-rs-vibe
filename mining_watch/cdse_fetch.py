"""CDSE (Copernicus Data Space Ecosystem) 取数器。

与 `mining_watch/fetch.py` 分开存放，避免取数器把 fetch 的 STAC/读取逻辑撑大。
- OAuth2 client_credentials 只从环境变量或显式参数读取，错误信息不回显 secret；
- STAC 用于 Sentinel-2 L2A 增量检索；
- OData 用于 Sentinel-1 IW SLC 场景枚举（同轨道建序由调用方完成）；
- 解析 `s2:processing_baseline` / `s2:boa_add_offset`，不写死反射率公式。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from . import multisource

CDSE_BAND_KEYS: dict[str, tuple[str, ...]] = {
    "blue": ("B02_10m", "B02", "blue"),
    "green": ("B03_10m", "B03", "green"),
    "red": ("B04_10m", "B04", "red"),
    "rededge1": ("B05_20m", "B05", "rededge1"),
    "nir": ("B08_10m", "B08", "nir"),
    "swir16": ("B11_20m", "B11", "swir16"),
    "swir22": ("B12_20m", "B12", "swir22"),
    "scl": ("SCL_20m", "SCL", "scl"),
}

S2_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: ["B02", "B03", "B04", "B05", "B08", "B11", "B12", "SCL"],
    output: {bands: 8, sampleType: "FLOAT32", noDataValue: -9999},
    mosaicking: "SIMPLE"
  };
}
function evaluatePixel(s) {
  return [s.B02, s.B03, s.B04, s.B05, s.B08, s.B11, s.B12, s.SCL];
}
"""

S1_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: [{
      datasource: "sentinel-1-grd",
      bands: ["VV", "VH"],
      orthorectify: true,
      backCoeff: "SIGMA0_ELLIPSOID"
    }],
    output: {bands: 2, sampleType: "FLOAT32", noDataValue: -9999}
  };
}
function evaluatePixel(s) {
  return [s.VV, s.VH];
}
"""


class CDSEFetcher:
    """Copernicus Data Space Ecosystem 取数器。"""

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        stac_url: str | None = None,
        odata_url: str | None = None,
        token_url: str | None = None,
    ) -> None:
        self.client_id = client_id or os.environ.get("CDSE_CLIENT_ID", "")
        self.client_secret = client_secret or os.environ.get("CDSE_CLIENT_SECRET", "")
        self.stac_url = (stac_url or os.environ.get("CDSE_STAC_URL")
                         or "https://stac.dataspace.copernicus.eu/v1").rstrip("/")
        self.odata_url = (odata_url or os.environ.get("CDSE_ODATA_URL")
                          or "https://catalogue.dataspace.copernicus.eu/odata/v1").rstrip("/")
        self.token_url = (token_url or os.environ.get("CDSE_TOKEN_URL")
                          or "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/"
                             "protocol/openid-connect/token")
        self.process_url = (os.environ.get("CDSE_PROCESS_URL")
                            or "https://sh.dataspace.copernicus.eu/api/v1/process")
        self._access_token: str | None = None
        self._expires_at = 0.0

    # ------------------------------------------------------------------ auth
    def token(self, force: bool = False) -> str:
        if not self.client_id or not self.client_secret:
            raise RuntimeError(
                "缺少 CDSE 凭据：请在 .env 设置 CDSE_CLIENT_ID / CDSE_CLIENT_SECRET"
                "（凭据不得写入仓库、日志或响应）"
            )
        if not force and self._access_token and time.time() < self._expires_at - 60:
            return self._access_token
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }).encode()
        req = urllib.request.Request(
            self.token_url, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "User-Agent": "mining-watch-cdse/0.1"},
        )
        try:
            data = _open_json(req)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"CDSE OAuth2 失败 HTTP {exc.code}（凭据未回显）") from exc
        self._access_token = data.get("access_token")
        self._expires_at = time.time() + float(data.get("expires_in") or 300)
        if not self._access_token:
            raise RuntimeError("CDSE OAuth2 响应缺少 access_token")
        return self._access_token

    def _request_json(self, url: str, *, method: str = "GET",
                      payload: dict | None = None, auth: bool = True,
                      retries: int = 3) -> dict[str, Any]:
        headers = {"Accept": "application/json", "User-Agent": "mining-watch-cdse/0.1"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token()}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        last: Exception | None = None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                return _open_json(req)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    headers["Authorization"] = f"Bearer {self.token(force=True)}"
                    continue
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                raise RuntimeError(
                    f"CDSE 请求失败 HTTP {exc.code}: {detail or exc.reason}"
                ) from exc
            except Exception as exc:  # 网络/TLS
                last = exc
                if attempt < retries - 1:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"CDSE 请求失败：{last}") from last
        raise RuntimeError(f"CDSE 请求失败：{last}")

    # ----------------------------------------------------------------- STAC
    def search(
        self,
        bbox: Iterable[float],
        datetime_range: str,
        max_cloud: float = 30,
        limit: int = 100,
        collection: str = "sentinel-2-l2a",
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "collections": [collection],
            "bbox": list(bbox),
            "datetime": rfc3339_range(datetime_range),
            "limit": int(limit),
            "query": {"eo:cloud_cover": {"lt": float(max_cloud)}},
        }
        url = f"{self.stac_url}/search"
        try:
            data = self._request_json(url, method="POST", payload=body)
        except RuntimeError as exc:
            # 部分 CDSE STAC 部署只支持 CQL2 filter，回退一次。
            if "HTTP 400" not in str(exc) and "HTTP 422" not in str(exc):
                raise
            body.pop("query", None)
            body["filter"] = f"eo:cloud_cover < {float(max_cloud)}"
            body["filter-lang"] = "cql2-text"
            data = self._request_json(url, method="POST", payload=body)
        feats = data.get("features") or []
        if not feats:
            raise RuntimeError(
                f"CDSE 在 {datetime_range} 无云量<{max_cloud}% 的 {collection} 影像"
            )
        return [self.normalize_item(item) for item in feats]

    def normalize_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """把 CDSE asset 键映射成 fetch 逻辑波段，并挂反射率口径。"""
        out = json.loads(json.dumps(item))
        assets = out.get("assets") or {}
        mapped: dict[str, Any] = {}
        missing = []
        for band, keys in CDSE_BAND_KEYS.items():
            href = None
            for key in keys:
                asset = assets.get(key)
                if asset and asset.get("href"):
                    href = asset["href"]
                    mapped[band] = {"href": href, "title": f"CDSE {key}"}
                    break
            if not href:
                missing.append(band)
        out["assets"] = {**assets, **mapped}
        out["_cdse_missing_bands"] = missing
        props = out.setdefault("properties", {})
        pb = (props.get("s2:processing_baseline")
              or props.get("processing:version")
              or props.get("eoproduct:processing_baseline"))
        explicit = props.get("s2:boa_add_offset", props.get("boa_add_offset"))
        scale = multisource.boa_add_offset(pb, explicit)
        multisource.attach_scale(out, scale)
        props["_processing_baseline"] = None if pb is None else str(pb)
        props["_provider"] = "cdse"
        return out

    def read_stack(
        self,
        items: list[dict[str, Any]],
        bbox: Iterable[float],
        resolution: int = 20,
        grid: tuple[Any, Any, int, int] | None = None,
        workers: int = 2,
    ) -> dict[str, Any]:
        return read_stack(items, bbox, resolution=resolution, grid=grid, workers=workers)

    # ------------------------------------------------------------ Process API
    def _request_bytes(self, url: str, payload: dict[str, Any], *,
                       accept: str = "image/tiff", retries: int = 3) -> bytes:
        import urllib.request

        headers = {
            "Authorization": f"Bearer {self.token()}",
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": "mining-watch-cdse/0.1",
        }
        data = json.dumps(payload).encode()
        last: Exception | None = None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    headers["Authorization"] = f"Bearer {self.token(force=True)}"
                    continue
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                raise RuntimeError(
                    f"CDSE Process API 失败 HTTP {exc.code}: {detail or exc.reason}"
                ) from exc
            except Exception as exc:  # 网络/TLS
                last = exc
                if attempt < retries - 1:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"CDSE Process API 失败：{last}") from last
        raise RuntimeError(f"CDSE Process API 失败：{last}")

    def _process_payload(self, evalscript: str, geometry: dict | None,
                         bbox: Iterable[float] | None, data: list[dict],
                         width: int, height: int) -> dict[str, Any]:
        if geometry:
            bounds: dict[str, Any] = {
                "geometry": geometry,
                "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"},
            }
        elif bbox:
            bounds = {"bbox": list(bbox),
                      "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"}}
        else:
            raise ValueError("geometry 与 bbox 至少提供一个")
        return {
            "input": {"bounds": bounds, "data": data},
            "output": {
                "width": int(width), "height": int(height),
                "responses": [{"identifier": "default",
                               "format": {"type": "image/tiff"}}],
            },
            "evalscript": evalscript,
        }

    def fetch_s2_river_patch(self, *, geometry: dict | None, bbox: Iterable[float] | None,
                             date_range: str, dst: str | Path, width: int, height: int,
                             max_cloud: float = 30.0, mosaicking_order: str = "leastCC",
                             scene_items: list[dict] | None = None) -> dict[str, Any]:
        """用 Sentinel Hub Process API 拉河道窄带 S2 L2A 8 波段 GeoTIFF（0~1 反射率）。

        `scene_items` 可传入 STAC 检索结果仅用于 manifest；Process API 自身按
        timeRange + maxCloudCoverage + mosaickingOrder 选景。
        """
        start, end = _split_range(date_range)
        data = [{
            "type": "sentinel-2-l2a",
            "dataFilter": {
                "timeRange": {"from": f"{start}T00:00:00Z", "to": f"{end}T23:59:59Z"},
                "maxCloudCoverage": float(max_cloud),
                "mosaickingOrder": mosaicking_order,
            },
            "processing": {"upsampling": "BILINEAR", "downsampling": "BILINEAR"},
        }]
        payload = self._process_payload(S2_EVALSCRIPT, geometry, bbox, data, width, height)
        try:
            content = self._request_bytes(self.process_url, payload)
        except RuntimeError as exc:
            # 配额/服务异常时退回 COG 窗口：只读河段 BBox，不下载整景
            target_bbox = list(bbox) if bbox else _geometry_bbox(geometry)
            item = _latest_scene_item(scene_items or [])
            if item and target_bbox:
                result = self.fetch_s2_cog_patch(item, target_bbox, dst)
                result["meta"]["process_error"] = str(exc)[:300]
                return result
            raise
        target = Path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        meta = {
            "platform": "cdse",
            "dataset": "sentinel-2-l2a",
            "band_order": ["blue", "green", "red", "rededge1", "nir", "swir16", "swir22", "scl"],
            "date_range": date_range,
            "max_cloud": max_cloud,
            "mosaicking_order": mosaicking_order,
            "width": width, "height": height,
            "reflectance": "Sentinel Hub L2A 归一化反射率（0~1），已处理 BOA_ADD_OFFSET",
            "scene_items": [item.get("id") for item in (scene_items or [])][:10],
            "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(
                timespec="seconds"),
        }
        multisource.write_json(target.with_suffix(".json"), meta)
        return {"path": str(target), "meta": meta}

    def fetch_s1_river_patch(self, *, geometry: dict | None, bbox: Iterable[float] | None,
                             date_range: str, dst: str | Path, width: int, height: int,
                             orbit_direction: str | None = None,
                             relative_orbit: int | None = None,
                             scene_items: list[dict] | None = None) -> dict[str, Any]:
        """Process API 拉同轨 S1 GRD VV/VH（dB，SIGMA0 椭球后向散射）。"""
        start, end = _split_range(date_range)
        data_filter: dict[str, Any] = {
            "timeRange": {"from": f"{start}T00:00:00Z", "to": f"{end}T23:59:59Z"},
            "mosaickingOrder": "mostRecent",
        }
        if orbit_direction:
            data_filter["orbitDirection"] = str(orbit_direction).upper()
        if relative_orbit is not None:
            data_filter["relativeOrbitNumber"] = int(relative_orbit)
        data = [{
            "type": "sentinel-1-grd",
            "dataFilter": data_filter,
            "processing": {"backCoeff": "SIGMA0_ELLIPSOID", "orthorectify": True},
        }]
        payload = self._process_payload(S1_EVALSCRIPT, geometry, bbox, data, width, height)
        content = self._request_bytes(self.process_url, payload)
        target = Path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        meta = {
            "platform": "cdse",
            "dataset": "sentinel-1-grd",
            "band_order": ["VV", "VH"],
            "unit": "dB",
            "date_range": date_range,
            "orbit_direction": orbit_direction,
            "relative_orbit": relative_orbit,
            "width": width, "height": height,
            "scene_items": [item.get("Id") or item.get("id") for item in (scene_items or [])][:10],
            "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(
                timespec="seconds"),
        }
        multisource.write_json(target.with_suffix(".json"), meta)
        return {"path": str(target), "meta": meta}

    def read_cog_window(self, href: str, bbox: Iterable[float], dst: str | Path,
                        *, bands: list[int] | None = None) -> dict[str, Any]:
        """S3/OData COG 窗口读取：只下载河段 BBox 对应块，不拉整景。"""
        import rasterio
        from rasterio.env import Env
        from rasterio.windows import from_bounds
        from rasterio.warp import transform_bounds

        target = Path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        headers = f"Authorization: Bearer {self.token()}"
        with Env(GDAL_HTTP_HEADERS=headers, GDAL_HTTP_TIMEOUT="60"):
            with rasterio.open(href) as src:
                left, bottom, right, top = transform_bounds(
                    "EPSG:4326", src.crs, *list(bbox), densify_pts=21)
                window = from_bounds(left, bottom, right, top, transform=src.transform)
                window = window.round_offsets().round_lengths()
                data = src.read(bands or None, window=window)
                profile = src.profile.copy()
                profile.update({
                    "height": data.shape[1], "width": data.shape[2],
                    "transform": src.window_transform(window),
                    "compress": "deflate",
                })
        with rasterio.open(target, "w", **profile) as out:
            out.write(data)
        return {"path": str(target), "crs": str(profile.get("crs")),
                "width": int(profile["width"]), "height": int(profile["height"])}

    def fetch_s2_cog_patch(self, item: dict[str, Any], bbox: Iterable[float],
                           dst: str | Path, *, resolution: float = 10.0) -> dict[str, Any]:
        """Process API 失败时的 COG 窗口回退：逐波段只读河段 BBox 并重采样到统一网格。"""
        import rasterio
        from rasterio.enums import Resampling
        from rasterio.env import Env
        from rasterio.warp import reproject, transform_bounds
        from rasterio.windows import from_bounds

        target = Path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        props = item.get("properties") or {}
        headers = f"Authorization: Bearer {self.token()}"

        def href_for(band: str) -> str:
            assets = item.get("assets") or {}
            for key in CDSE_BAND_KEYS[band]:
                asset = assets.get(key)
                if asset and asset.get("href"):
                    return asset["href"]
            raise RuntimeError(f"COG 回退缺少波段 {band}（{item.get('id')}）")

        stack = []
        profile = None
        ref_transform = ref_crs = None
        ref_shape = None
        with Env(GDAL_HTTP_HEADERS=headers, GDAL_HTTP_TIMEOUT="60"):
            for band in ("blue", "green", "red", "rededge1", "nir",
                         "swir16", "swir22", "scl"):
                with rasterio.open(href_for(band)) as src:
                    left, bottom, right, top = transform_bounds(
                        "EPSG:4326", src.crs, *list(bbox), densify_pts=21)
                    window = from_bounds(left, bottom, right, top, transform=src.transform)
                    window = window.round_offsets().round_lengths()
                    arr = src.read(1, window=window).astype("float32")
                    nodata = src.nodata
                    if band != "scl":
                        # 重采样前先把 0/nodata 变 NaN，避免边缘零值混入。
                        arr[arr == 0] = np.nan
                        if nodata is not None:
                            arr[arr == nodata] = np.nan
                        arr = multisource.apply_boa_scale(arr, props)
                    if ref_shape is None:
                        ref_shape = arr.shape
                        ref_transform = src.window_transform(window)
                        ref_crs = src.crs
                        profile = src.profile.copy()
                    elif arr.shape != ref_shape:
                        out = np.full(ref_shape, np.nan, dtype="float32")
                        reproject(
                            source=arr, destination=out,
                            src_transform=src.window_transform(window), src_crs=src.crs,
                            dst_transform=ref_transform, dst_crs=ref_crs,
                            src_nodata=(np.nan if band != "scl" else nodata),
                            dst_nodata=np.nan,
                            resampling=(Resampling.nearest if band == "scl"
                                        else Resampling.bilinear),
                        )
                        arr = out
                    stack.append(arr)
        profile.update({
            "count": len(stack), "height": ref_shape[0], "width": ref_shape[1],
            "transform": ref_transform, "crs": ref_crs,
            "dtype": "float32", "compress": "deflate",
        })
        with rasterio.open(target, "w", **profile) as out:
            out.write(np.stack(stack).astype("float32"))
            out.descriptions = tuple(
                ["blue", "green", "red", "rededge1", "nir", "swir16", "swir22", "scl"])
        meta = {
            "platform": "cdse", "dataset": "sentinel-2-l2a", "fallback": "cog_window",
            "band_order": ["blue", "green", "red", "rededge1", "nir",
                           "swir16", "swir22", "scl"],
            "item_id": item.get("id"), "bbox": list(bbox),
            "reflectance": "BOA offset 按 item 元数据应用（缺失时按 DN/10000 兼容）",
            "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(
                timespec="seconds"),
        }
        multisource.write_json(target.with_suffix(".json"), meta)
        return {"path": str(target), "meta": meta}

    # ---------------------------------------------------------------- OData
    def search_odata(
        self,
        *,
        collection: str = "SENTINEL-1",
        product_type: str | None = None,
        operational_mode: str | None = None,
        polarisation: str | None = None,
        bbox: Iterable[float] | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """用 OData 枚举 S1 SLC 场景；同轨道筛选在调用方完成。"""
        filters = [f"Collection/Name eq '{collection}'"]
        if start:
            filters.append(f"ContentDate/Start ge {start}T00:00:00.000Z")
        if end:
            filters.append(f"ContentDate/Start le {end}T23:59:59.999Z")
        if bbox:
            coords = list(bbox)
            if len(coords) >= 4:
                minx, miny, maxx, maxy = coords[:4]
                polygon = (f"POLYGON(({minx} {miny},{maxx} {miny},{maxx} {maxy},"
                           f"{minx} {maxy},{minx} {miny}))")
                filters.append(
                    f"OData.CSC.Intersects(area=geography'SRID=4326;{polygon}')"
                )
        for name, value in (
            ("productType", product_type),
            ("operationalMode", operational_mode),
            ("polarisationChannels", polarisation),
        ):
            if value:
                filters.append(
                    "Attributes/OData.CSC.StringAttribute/any("
                    f"att:att/Name eq '{name}' and "
                    f"att/OData.CSC.StringAttribute/Value eq '{value}')"
                )
        query = urllib.parse.urlencode({
            "$filter": " and ".join(filters),
            "$top": int(limit),
            "$expand": "Attributes",
            "$orderby": "ContentDate/Start desc",
        })
        data = self._request_json(f"{self.odata_url}/Products?{query}")
        return data.get("value") or []

    @staticmethod
    def attr(product: dict[str, Any], name: str) -> Any:
        for item in product.get("Attributes") or []:
            if item.get("Name") == name:
                return item.get("Value")
        return None


def cdse_fetcher_from_env() -> CDSEFetcher:
    return CDSEFetcher()


def _split_range(date_range: str) -> tuple[str, str]:
    """支持 `YYYY-MM-DD/YYYY-MM-DD` 与 `YYYY-MM-DD..YYYY-MM-DD`。"""
    text = str(date_range or "").strip()
    if "/" in text:
        start, end = text.split("/", 1)
    elif ".." in text:
        start, end = text.split("..", 1)
    elif text:
        start = end = text
    else:
        raise ValueError("date_range 不能为空")
    return start.strip()[:10], end.strip()[:10]


def _geometry_bbox(geometry: dict | None) -> list[float] | None:
    if not geometry:
        return None
    xs: list[float] = []
    ys: list[float] = []

    def walk(value):
        if isinstance(value, (list, tuple)):
            if len(value) >= 2 and all(isinstance(v, (int, float)) for v in value[:2]):
                xs.append(float(value[0]))
                ys.append(float(value[1]))
            else:
                for item in value:
                    walk(item)

    walk(geometry.get("coordinates"))
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def _latest_scene_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None

    def key(item: dict[str, Any]) -> str:
        props = item.get("properties") or {}
        return str(props.get("datetime") or (item.get("ContentDate") or {}).get("Start") or "")

    return max(items, key=key)


def group_s1_orbits(products: list[dict[str, Any]]) -> dict[tuple[str, int], list[dict]]:
    """按（升降轨, 相对轨道号）分组；禁止混轨干涉。"""
    groups: dict[tuple[str, int], list[dict]] = {}
    for product in products:
        direction = CDSEFetcher.attr(product, "orbitDirection")
        orbit = CDSEFetcher.attr(product, "relativeOrbitNumber")
        if not direction or orbit is None:
            continue
        try:
            key = (str(direction).upper(), int(orbit))
        except (TypeError, ValueError):
            continue
        groups.setdefault(key, []).append(product)
    for value in groups.values():
        value.sort(key=lambda p: str(p.get("ContentDate", {}).get("Start") or ""))
    return groups
# 延迟导入，避免 fetch.py 末尾反向导入 cdse_fetch 时形成部分初始化循环。
from .fetch import _open_json, read_stack, rfc3339_range  # noqa: E402,F401
