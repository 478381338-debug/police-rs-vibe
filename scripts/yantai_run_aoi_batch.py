"""其余生产 AOI 的年度检测批处理（一条命令跑完导出→检测→排假→证据包）。

覆盖 `wulonghe_hills`、`laizhou`、`zhaoyuan`（以及任意 config 内 AOI）。
外部依赖：GEE 凭据（`.env` 的 GEE_PROJECT + 已登录）与可用的外网 HTTPS。

用法：
  # 先看计划与网络状态，不执行
  .venv\\Scripts\\python.exe scripts/yantai_run_aoi_batch.py --dry-run
  # 网络恢复后执行
  .venv\\Scripts\\python.exe scripts/yantai_run_aoi_batch.py --run \
      --aois wulonghe_hills,laizhou,zhaoyuan
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
OUT = ROOT / "data" / "yantai_2025_v2"


def _commands(aoi: str) -> list[list[str]]:
    return [
        [str(PY), "scripts/gee/export_mining_activity_2025_2026.py",
         "--aoi", aoi, "--years", "2022,2023,2024,2025,2026"],
        [str(PY), "scripts/yantai_mining_activity_annual.py", "--aoi", aoi],
        [str(PY), "scripts/yantai_filter_landcover.py", "--candidates",
         f"data/yantai_2025_v2/mining_activity_annual_{aoi}.geojson"],
        [str(PY), "scripts/yantai_mining_remining_annual.py", "--aoi", aoi],
        [str(PY), "scripts/yantai_build_evidence_pack.py", "--candidates",
         f"data/yantai_2025_v2/mining_activity_annual_{aoi}_landcover.geojson",
         "--limit", "20", "--source", "local", "--fast"],
        [str(PY), "scripts/yantai_build_evidence_pack.py", "--candidates",
         f"data/yantai_2025_v2/mining_remining_annual_{aoi}.geojson",
         "--limit", "10", "--source", "local", "--fast"],
        [str(PY), "scripts/yantai_reverify_evidence.py"],
    ]


def _network() -> dict:
    probes = {
        "gee_oauth": "https://oauth2.googleapis.com/token",
        "gee_api": "https://earthengine.googleapis.com/",
    }
    state = {}
    for key, url in probes.items():
        try:
            urllib.request.urlopen(url, timeout=8)
            state[key] = "ok"
        except Exception as exc:  # noqa: BLE001
            state[key] = f"blocked: {type(exc).__name__}"
    return state


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--aois", default="wulonghe_hills,laizhou,zhaoyuan")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    aois = [a.strip() for a in args.aois.split(",") if a.strip()]
    network = _network() if args.dry_run or not args.run else {}
    plan = {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "aois": aois, "network": network,
            "steps": {aoi: [" ".join(cmd) for cmd in _commands(aoi)]
                      for aoi in aois},
            "note": ("年度合成仅支持 GEE 导出；GEE 不可达时本批次无法执行，"
                     "已检验的 mining_belt 结果不受影响。")}
    (OUT / "aoi_batch_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"aois": aois, "network": network,
                      "plan": str((OUT / 'aoi_batch_plan.json').relative_to(ROOT))},
                     ensure_ascii=False, indent=1))
    if not args.run:
        print("[batch] dry-run：未执行；网络恢复后加 --run")
        return
    if any(str(v).startswith("blocked") for v in network.values()):
        raise SystemExit("GEE 网络不可达，终止批次")
    for aoi in aois:
        for cmd in _commands(aoi):
            print("[batch]", " ".join(cmd), flush=True)
            subprocess.run(cmd, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()