"""并行分块下载大文件（HTTP Range），用于 download.qgis.org 这类单连接限速的源。

用法：python scripts/download_parallel.py URL OUT [workers] [chunk_mb]
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import sys
import threading
import time
from pathlib import Path

import requests

URL = sys.argv[1]
OUT = Path(sys.argv[2])
WORKERS = int(sys.argv[3]) if len(sys.argv) > 3 else 8
CHUNK = (int(sys.argv[4]) if len(sys.argv) > 4 else 8) * 1024 * 1024

PARTS = OUT.with_suffix(OUT.suffix + ".parts")
PARTS.mkdir(parents=True, exist_ok=True)

session = requests.Session()
session.trust_env = False
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

r = session.head(URL, headers=HEADERS, timeout=60, allow_redirects=True)
total = int(r.headers["Content-Length"])
print(f"[dl] {URL}\n[dl] total {total/1e6:.1f} MB, workers {WORKERS}, chunk {CHUNK/1e6:.0f} MB")

chunks = [(i, min(i + CHUNK, total) - 1) for i in range(0, total, CHUNK)]
lock = threading.Lock()
done_bytes = 0
t0 = time.time()


def fetch(task):
    idx, (start, end) = task
    part = PARTS / f"{idx:05d}.part"
    want = end - start + 1
    if part.exists() and part.stat().st_size == want:
        return want
    for attempt in range(6):
        try:
            got = part.stat().st_size if part.exists() else 0
            if got >= want:
                return want
            h = dict(HEADERS, Range=f"bytes={start+got}-{end}")
            with session.get(URL, headers=h, timeout=120, stream=True) as resp:
                resp.raise_for_status()
                with open(part, "ab") as f:
                    for block in resp.iter_content(1 << 16):
                        f.write(block)
            if part.stat().st_size == want:
                return want
        except Exception as ex:
            print(f"[dl] chunk {idx} attempt {attempt+1} err: {str(ex)[:100]}")
            time.sleep(2 + attempt * 3)
    return part.stat().st_size if part.exists() else 0


with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
    futs = {pool.submit(fetch, t): t for t in enumerate(chunks)}
    finished = 0
    for fut in cf.as_completed(futs):
        n = fut.result()
        with lock:
            done_bytes += n
            finished += 1
            speed = done_bytes / max(0.1, time.time() - t0) / 1e6
            print(f"[dl] {finished}/{len(chunks)} chunks  {done_bytes/1e6:.1f}/{total/1e6:.1f} MB  {speed:.2f} MB/s")

with open(OUT, "wb") as out:
    for idx, _ in enumerate(chunks):
        with open(PARTS / f"{idx:05d}.part", "rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                out.write(b)

size = OUT.stat().st_size
print(f"[dl] done {OUT} {size/1e6:.1f} MB (expected {total/1e6:.1f})")
if size != total:
    print("[dl] SIZE MISMATCH")
    sys.exit(1)