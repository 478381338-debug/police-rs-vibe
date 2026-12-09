"""为已检验事件补 Wayback 高分双期切片（带官方释放日期）。

复用 `scripts/yantai_blind60_build.py` 的切片函数与 2024/2026 释放版：
  baseline: 2024-06-06, release 12428
  target:   2026-06-30, release 32246
输出到每个证据包目录：
  `wayback_2024_crop.png`、`wayback_2026_crop.png`、`wayback_pair.json`

当前外网 HTTPS 不可达时只写 `wayback_plan.json`，不伪造图片。

用法：
  .venv\\Scripts\\python.exe scripts/yantai_wayback_pairs.py --dry-run
  .venv\\Scripts\\python.exe scripts/yantai_wayback_pairs.py --run
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "data" / "yantai_verified_2025_2026"
PLAN = ROOT / "data" / "yantai_verified_2025_2026" / "wayback_plan.json"
PHASES = {
    "2024": {"date": "2024-06-06", "release": "12428"},
    "2026": {"date": "2026-06-30", "release": "32246"},
}


def _blind_module():
    path = ROOT / "scripts" / "yantai_blind60_build.py"
    spec = importlib.util.spec_from_file_location("blind60_build", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reachable() -> tuple[bool, str]:
    url = ("https://wayback.maptiles.arcgis.com/arcgis/rest/services/"
           "World_Imagery/WMTS/1.0.0/default028mm/MapServer/tile/12428/1/0/0")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            return resp.status == 200, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:80]}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    packs = []
    for path in sorted(EVIDENCE.glob("*/evidence.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        verify = doc.get("verification") or {}
        if verify.get("status") not in ("verified_2025_2026",
                                        "verified_2026_persistent"):
            continue
        props = doc.get("candidate") or {}
        packs.append({"event_id": props["event_id"],
                      "lonlat": props["centroid_lonlat"],
                      "dir": str(path.parent.relative_to(ROOT))})

    ok, detail = _reachable()
    plan = {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "reachable": ok, "reachability_detail": detail,
            "phases": PHASES, "packs": packs}
    PLAN.write_text(json.dumps(plan, ensure_ascii=False, indent=1),
                    encoding="utf-8")
    print(json.dumps({"packs": len(packs), "reachable": ok,
                      "detail": detail, "plan": str(PLAN.relative_to(ROOT))},
                     ensure_ascii=False, indent=1))
    if not args.run:
        print(("[wayback] 外网不可达，只写计划；网络恢复后加 --run"
               if not ok else "[wayback] dry-run：未下载"))
        return
    if not ok:
        print("[wayback] 探测失败仍尝试逐包下载（网络抖动）")

    module = _blind_module()
    for pack in packs:
        outdir = ROOT / pack["dir"]
        lon, lat = pack["lonlat"]
        status = {}
        for label, spec in PHASES.items():
            out = outdir / f"wayback_{label}_crop.png"
            try:
                info = module.build_chip(lon, lat, spec["release"], out, z=17)
                status[label] = {"ok": True, **spec, "file": out.name,
                                 "info": info}
            except Exception as exc:  # noqa: BLE001
                status[label] = {"ok": False, "error": str(exc)[:120]}
        (outdir / "wayback_pair.json").write_text(
            json.dumps({"event_id": pack["event_id"], "phases": PHASES,
                        "status": status,
                        "note": ("2024-06-06 / 2026-06-30 是 Esri Wayback 释放版日期，"
                                 "不等于单瓦片拍摄日期；未取得 SRC_DATE2 前不得"
                                 "当作 2025/2026 变化证据，只作高分形态对照。")},
                       ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"[wayback] {pack['event_id']} "
              f"{ {k: v.get('ok') for k, v in status.items()} }", flush=True)


if __name__ == "__main__":
    main()