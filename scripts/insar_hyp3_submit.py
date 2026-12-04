"""Sentinel-1 InSAR 形变：ASF HyP3 批量提交（5 个陆地矿区，双低植被期）。

用途：把“最小可行组合”里缺的 InSAR 这一段跑起来。脚本只负责检索、配对、
提交、下载与统计，不在本机做相位解缠。

口径：
- 只处理 Sentinel-1 IW SLC，按（升降轨, 相对轨道, path, frame）分组；
- 同一批任务严禁混轨（不同 flightDirection / relativeOrbit 直接拒绝）；
- 默认两个低植被窗：2025-11-01..2026-03-31、2026-11-01..今天；
- 短基线 12–24 天；跨窗不配对；
- 输出 LOS 向形变，不是垂直沉降；植被区 C 波段失相干风险仍在。

用法：
  # 干跑：只检索并列出轨道分组与候选对，不提交
  .venv\\Scripts\\python.exe scripts/insar_hyp3_submit.py --dry-run
  # 提交某一组（序号来自干跑输出）的前 2 对做试验
  .venv\\Scripts\\python.exe scripts/insar_hyp3_submit.py --submit --group 1 --max-pairs 2
  # 只提交不等待（作业在云端异步跑）
  ... --submit --group 1 --max-pairs 4 --no-watch

Earthdata 凭据：`~/.netrc` 或 EARTHDATA_USERNAME / EARTHDATA_PASSWORD。
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config_yantai.yaml"
DEFAULT_AOIS = ("zhaoyuan", "laizhou", "longkou", "penglai", "qixia")
DEFAULT_WINDOWS = ("2025-11-01:2026-03-31",)


def _bbox_wkt(bbox: list[float]) -> str:
    west, south, east, north = bbox
    return (f"POLYGON(({west} {south},{east} {south},{east} {north},"
            f"{west} {north},{west} {south}))")


def load_aois(names: tuple[str, ...]) -> dict[str, str]:
    """从 config_yantai.yaml 读取业务 AOI 的 bbox，转 ASF intersectsWith WKT。"""
    import yaml

    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    aois = config.get("aois") or {}
    out: dict[str, str] = {}
    for name in names:
        spec = aois.get(name) or {}
        bbox = spec.get("bbox")
        if not bbox or len(bbox) != 4:
            raise SystemExit(f"config_yantai.yaml 缺少 AOI {name} 的 bbox")
        out[name] = _bbox_wkt([float(v) for v in bbox])
    return out


def search_slc(start: str, end: str, aoi_wkt: str):
    import asf_search as asf

    return asf.search(
        platform="Sentinel-1",
        processingLevel="SLC",
        beamMode="IW",
        intersectsWith=aoi_wkt,
        start=start,
        end=end,
    )


def collect_scenes(windows: tuple[str, ...], aois: dict[str, str]) -> dict:
    """按 AOI × 时间窗检索，按 sceneName 去重并记录命中的 AOI。"""
    scenes: dict[str, dict] = {}
    for tag, wkt in aois.items():
        for window in windows:
            start, end = window.split(":")
            results = search_slc(f"{start}T00:00:00Z", f"{end}T23:59:59Z", wkt)
            for result in results:
                p = result.properties
                scene = p["sceneName"]
                item = scenes.setdefault(scene, {
                    "scene": scene,
                    "date": datetime.fromisoformat(
                        p["startTime"].replace("Z", "+00:00")),
                    "direction": p.get("flightDirection"),
                    # ASF 的 S1 结果没有 relativeOrbit 字段；pathNumber 即相对轨道号。
                    "rel_orbit": p.get("relativeOrbit") or p.get("pathNumber"),
                    "path": p.get("pathNumber"),
                    "frame": p.get("frameNumber"),
                    "aois": set(),
                })
                item["aois"].add(tag)
    return scenes


def build_groups(scenes: dict, windows: tuple[str, ...],
                 min_days: int, max_days: int) -> list[dict]:
    """按单轨（方向+相对轨道+path+frame）分组，组内只做短基线相邻配对。"""
    grouped: dict[tuple, list[dict]] = {}
    for item in scenes.values():
        key = (item["direction"], item["rel_orbit"], item["path"], item["frame"])
        grouped.setdefault(key, []).append(item)
    groups = []
    for key, rows in grouped.items():
        rows.sort(key=lambda x: x["date"])
        pairs = []
        for window in windows:
            start, end = (date.fromisoformat(part) for part in window.split(":"))
            in_window = [r for r in rows if start <= r["date"].date() <= end]
            for a, b in zip(in_window, in_window[1:]):
                # 按日历日差取整，避免 startTime 秒级漂移把 12 天算成 11 天。
                dt = (b["date"].date() - a["date"].date()).days
                if min_days <= dt <= max_days:
                    pairs.append((a, b, dt))
        if not pairs:
            continue
        covered = sorted(set().union(*(r["aois"] for r in rows)))
        groups.append({
            "key": key,
            "direction": key[0],
            "rel_orbit": key[1],
            "path": key[2],
            "frame": key[3],
            "scenes": len(rows),
            "pairs": pairs,
            "covered": covered,
        })
    groups.sort(key=lambda g: (-len(g["pairs"]), str(g["key"])))
    return groups


def _print_groups(groups: list[dict], requested: tuple[str, ...], limit: int = 20) -> None:
    print(f"轨道分组：{len(groups)} 组（每组内同方向/同相对轨道/同 frame）")
    for index, group in enumerate(groups, start=1):
        covered = group["covered"]
        mark = "全覆盖" if set(requested) <= set(covered) else f"{len(covered)}/{len(requested)}"
        print(f"\n[{index}] {group['direction']} rel={group['rel_orbit']} "
              f"path={group['path']} frame={group['frame']} · "
              f"{group['scenes']} 景 / {len(group['pairs'])} 对 · AOI {mark}")
        for a, b, dt in group["pairs"][:limit]:
            print(f"    {a['date']:%Y-%m-%d} -> {b['date']:%Y-%m-%d}  dt={dt}d  "
                  f"{a['scene']} / {b['scene']}")
        if len(group["pairs"]) > limit:
            print(f"    …… 另 {len(group['pairs']) - limit} 对")


def _job_record(name: str, a: dict, b: dict, dt: int, job) -> dict:
    return {
        "name": name,
        "job_id": job.job_id,
        "status_code": job.status_code,
        "reference": a["scene"],
        "secondary": b["scene"],
        "baseline_days": dt,
        "orbit_direction": a["direction"],
        "relative_orbit": a["rel_orbit"],
        "path": a["path"],
        "frame": a["frame"],
        "aois": sorted(set(a["aois"]) | set(b["aois"])),
        "files": [],
    }


def submit(groups: list[dict], selected: list[int], out_dir: Path,
           max_pairs: int, watch: bool) -> list[dict]:
    import hyp3_sdk as sdk

    chosen = [groups[i - 1] for i in selected]
    tracks = {(g["direction"], g["rel_orbit"]) for g in chosen}
    if len(tracks) > 1:
        raise SystemExit(f"严禁混轨：所选分组跨 {sorted(tracks)}")

    pairs = [(a, b, dt) for group in chosen for a, b, dt in group["pairs"]]
    pairs.sort(key=lambda item: (item[0]["date"], item[1]["date"]))
    pairs = pairs[:max_pairs]

    hyp3 = sdk.HyP3()  # 读取 EARTHDATA_USERNAME/PASSWORD 或 ~/.netrc
    out_dir.mkdir(parents=True, exist_ok=True)
    previous: dict[str, dict] = {}
    manifest_path = out_dir / "hyp3_jobs.json"
    if manifest_path.is_file():
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        previous = {item["name"]: item for item in payload.get("jobs") or []
                    if item.get("name")}

    records: list[dict] = []
    jobs = []
    for a, b, dt in pairs:
        name = f"YT_{a['date']:%Y%m%d}_{b['date']:%Y%m%d}"
        record = previous.get(name)
        job = None
        if record and record.get("job_id"):
            try:
                job = hyp3.get_job_by_id(record["job_id"])
            except Exception:  # noqa: BLE001 - 本地记录失效时回退远端按名查询
                job = None
        if job is None:
            # 崩溃后重跑时按作业名去重，避免重复消耗额度。
            found = hyp3.find_jobs(name=name)
            job = found.jobs[0] if len(found) else None
            if job is not None:
                record = None
        if job is not None:
            print(f"reuse {name}  job={job.job_id} status={job.status_code}")
            records.append(record or _job_record(name, a, b, dt, job))
            jobs.append(job)
            continue

        print(f"submit {name}  {a['scene']} / {b['scene']}")
        batch = hyp3.submit_insar_job(
            a["scene"], b["scene"], name=name,
            include_displacement_maps=True,
            include_dem=True,
            include_inc_map=True,
        )
        if len(batch) != 1:
            raise RuntimeError(f"{name}: HyP3 返回 {len(batch)} 个作业，预期 1 个")
        job = batch.jobs[0]
        jobs.append(job)
        records.append(_job_record(name, a, b, dt, job))
    _write_manifest(out_dir, records)

    if watch:
        for job, record in zip(jobs, records):
            job = hyp3.watch(job)
            record["status_code"] = job.status_code
            if job.succeeded():
                files = job.download_files(location=str(out_dir))
                record["files"] = [str(path) for path in files]
                print(f"downloaded {len(files)} files for {record['name']}")
            else:
                print(f"job {record['name']} status={job.status_code}")
            _write_manifest(out_dir, records)
    return records


def _write_manifest(out_dir: Path, records: list[dict]) -> None:
    (out_dir / "hyp3_jobs.json").write_text(
        json.dumps({"generated_at": datetime.now().astimezone().isoformat(),
                    "jobs": records}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def summarize(out_dir: Path) -> None:
    """统计 HyP3 产品中的 LOS 形变栅格范围；不做相位解缠。"""
    import numpy as np
    import rasterio

    rows = []
    for p in sorted(out_dir.rglob("*displacement*.tif")):
        with rasterio.open(p) as ds:
            a = ds.read(1, masked=True)
            rows.append({
                "file": str(p),
                "min_m": float(a.min()),
                "max_m": float(a.max()),
                "mean_m": float(a.mean()),
                "p05_m": float(np.percentile(a.compressed(), 5)),
                "p95_m": float(np.percentile(a.compressed(), 95)),
            })
    (out_dir / "insar_summary.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(rows, ensure_ascii=False, indent=2))


def _download_ok(paths: list[str]) -> bool:
    """校验已下载文件：zip 必须能完整读出目录，tif 必须能被 rasterio 打开。"""
    import zipfile

    for raw in paths:
        path = Path(raw)
        if not path.is_file() or path.stat().st_size == 0:
            return False
        if path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as archive:
                    if archive.testzip() is not None:
                        return False
            except Exception:  # noqa: BLE001 - 残包/截断包
                return False
        elif path.suffix.lower() in (".tif", ".tiff"):
            try:
                import rasterio

                with rasterio.open(path) as dataset:
                    if dataset.width <= 0 or dataset.height <= 0:
                        return False
            except Exception:  # noqa: BLE001
                return False
    return True


def _remove_invalid_downloads(out_dir: Path, before: set[Path],
                              record: dict) -> None:
    new_files = [path for path in out_dir.glob("*") if path not in before]
    if not _download_ok([str(path) for path in new_files]):
        for path in new_files:
            try:
                path.unlink()
            except OSError:
                pass
        record["files"] = []


def watch_existing(out_dir: Path, timeout: int) -> list[dict]:
    """按 hyp3_jobs.json 续跑：校验残包、重试网络中断、成功后下载。"""
    import hyp3_sdk as sdk

    path = out_dir / "hyp3_jobs.json"
    if not path.is_file():
        raise SystemExit(f"找不到 {path}；先执行 --submit --no-watch")
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("jobs") or []
    hyp3 = sdk.HyP3()
    for record in records:
        if record.get("files"):
            if _download_ok(record["files"]):
                continue
            for raw in record["files"]:
                try:
                    Path(raw).unlink()
                except OSError:
                    pass
            record["files"] = []
        if record.get("status_code") in ("FAILED", "CANCELED", "EXPIRED"):
            continue
        try:
            job = hyp3.get_job_by_id(record["job_id"])
            job = hyp3.watch(job, timeout=timeout)
            record["status_code"] = job.status_code
            if job.succeeded():
                before = {path for path in out_dir.glob("*")}
                try:
                    files = job.download_files(location=str(out_dir))
                except Exception as exc:  # noqa: BLE001 - 断流后删残包，下次续传
                    record["watch_error"] = f"download: {exc}"
                    _remove_invalid_downloads(out_dir, before, record)
                    _write_manifest(out_dir, records)
                    print(f"{record['name']}: download interrupted -> retry later")
                    continue
                record["files"] = [str(item) for item in files]
                record.pop("watch_error", None)
        except Exception as exc:  # noqa: BLE001 - 网络/超时写回清单，便于续跑
            record["watch_error"] = str(exc)
            _write_manifest(out_dir, records)
            print(f"{record['name']}: watch error -> {exc}")
            continue
        _write_manifest(out_dir, records)
        print(f"{record['name']}: {record['status_code']}")
    return records


def main() -> None:
    ap = argparse.ArgumentParser(description="ASF HyP3 五矿区 InSAR 批量提交")
    ap.add_argument("--aois", default=",".join(DEFAULT_AOIS))
    ap.add_argument("--window", action="append", default=None,
                    help="低植被窗 start:end；可重复，默认 2025-11-01:2026-03-31 "
                         "与 2026-11-01:今天")
    ap.add_argument("--min-days", type=int, default=12)
    ap.add_argument("--max-days", type=int, default=24)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--submit", action="store_true")
    ap.add_argument("--group", action="append", type=int, default=None,
                    help="要提交的分组序号（可重复）；必须同方向同相对轨道")
    ap.add_argument("--max-pairs", type=int, default=2)
    ap.add_argument("--no-watch", action="store_true", help="只提交，不等待/下载")
    ap.add_argument("--watch-only", action="store_true",
                    help="不提交，只按 --out 下的 hyp3_jobs.json 继续等待/下载")
    ap.add_argument("--timeout", type=int, default=10800, help="单作业等待秒数")
    ap.add_argument("--out", default="data/yantai_hyp3/20261204")
    args = ap.parse_args()

    if args.watch_only:
        records = watch_existing(Path(args.out), args.timeout)
        print(f"\n已处理 {len(records)} 个作业 -> {args.out}/hyp3_jobs.json")
        summarize(Path(args.out))
        return
    if not args.submit:
        args.dry_run = True
    if args.dry_run and args.submit:
        raise SystemExit("--dry-run 与 --submit 不能同时使用")
    if args.submit and not args.group:
        raise SystemExit("提交前必须用 --group 指定干跑输出中的分组序号（严禁混轨）")

    aoi_names = tuple(part.strip() for part in args.aois.split(",") if part.strip())
    aois = load_aois(aoi_names)
    windows = tuple(args.window) if args.window else (
        DEFAULT_WINDOWS[0], f"2026-11-01:{date.today().isoformat()}")
    for window in windows:
        start, end = window.split(":")
        if date.fromisoformat(start) > date.fromisoformat(end):
            raise SystemExit(f"非法时间窗：{window}")

    scenes = collect_scenes(windows, aois)
    groups = build_groups(scenes, windows, args.min_days, args.max_days)
    print(f"时间窗：{', '.join(windows)}；SLC 景数（去重）：{len(scenes)}")
    _print_groups(groups, aoi_names)

    if args.dry_run:
        print("\n干跑结束，未提交任何 HyP3 作业。")
        return

    records = submit(groups, args.group, Path(args.out), args.max_pairs,
                     watch=not args.no_watch)
    print(f"\n已提交 {len(records)} 对 -> {args.out}/hyp3_jobs.json")
    if not args.no_watch:
        summarize(Path(args.out))


if __name__ == "__main__":
    main()