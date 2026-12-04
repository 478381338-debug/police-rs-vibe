"""解压 HyP3 INSAR_GAMMA 产品包，只保留位移/相位/相干/几何 TIF。

用法：
  .venv\\Scripts\\python.exe scripts/insar_hyp3_extract.py \
      --src data/yantai_hyp3/20261204 --out data/yantai_hyp3/20261204/extracted
"""
from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

KEEP_SUFFIXES = (
    "_unw_phase.tif", "_corr.tif", "_los_disp.tif", "_vert_disp.tif",
    "_inc_map.tif", "_dem.tif", "_water_mask.tif",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="解压 HyP3 产品包")
    parser.add_argument("--src", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    out_dir = args.out or (args.src / "extracted")
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    skipped = 0
    for archive_path in sorted(args.src.glob("*.zip")):
        try:
            with zipfile.ZipFile(archive_path) as archive:
                if archive.testzip() is not None:
                    print(f"[skip] 残包：{archive_path.name}")
                    skipped += 1
                    continue
                for member in archive.namelist():
                    if not member.lower().endswith(KEEP_SUFFIXES):
                        continue
                    target = out_dir / Path(member).name
                    if target.is_file() and target.stat().st_size == archive.getinfo(member).file_size:
                        continue
                    with archive.open(member) as source, target.open("wb") as sink:
                        sink.write(source.read())
                    extracted += 1
                    print(f"[extract] {target.name}")
        except (zipfile.BadZipFile, OSError) as exc:
            print(f"[skip] {archive_path.name}: {exc}")
            skipped += 1
    print(f"[done] extracted={extracted} skipped={skipped} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())