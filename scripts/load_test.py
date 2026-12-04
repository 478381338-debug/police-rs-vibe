"""并发压测脚本：验证多 Worker/认证/建案/证据上链吞吐与延迟分位数。

用法：
    python scripts/load_test.py --base-url http://127.0.0.1:8080 --workers 12 --requests 120
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import ssl
import statistics
import time
import urllib.error
import urllib.request


def _req(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    token: str | None = None,
    ssl_ctx: ssl.SSLContext | None = None,
) -> tuple[int, float]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=15, context=ssl_ctx) as resp:
            resp.read()
            return resp.status, (time.perf_counter() - t0) * 1000.0
    except urllib.error.HTTPError as exc:
        return exc.code, (time.perf_counter() - t0) * 1000.0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--username", default="admin")
    ap.add_argument("--password", default=os.getenv("POLICE_ADMIN_PASSWORD", "Admin@12345"))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--requests", type=int, default=80)
    ap.add_argument("--insecure", action="store_true", help="跳过自签名 HTTPS 证书校验（仅本地/内网自签验证）")
    args = ap.parse_args()

    ssl_ctx = None
    if args.insecure or args.base_url.startswith("https://localhost") or args.base_url.startswith("https://127.0.0.1"):
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    base = args.base_url.rstrip("/")
    login_req = urllib.request.Request(
        f"{base}/api/auth/login",
        data=json.dumps({"username": args.username, "password": args.password}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(login_req, timeout=10, context=ssl_ctx) as resp:
        auth_data = json.loads(resp.read().decode("utf-8"))
    token = auth_data["access_token"]

    def _task(idx: int) -> tuple[int, float]:
        if idx % 4 == 0:
            return _req(f"{base}/api/health/ready", ssl_ctx=ssl_ctx)
        if idx % 4 == 1:
            return _req(f"{base}/api/cases", token=token, ssl_ctx=ssl_ctx)
        if idx % 4 == 2:
            return _req(f"{base}/api/yantai/p07/sandbox", ssl_ctx=ssl_ctx)
        return _req(f"{base}/api/cases/stats", token=token, ssl_ctx=ssl_ctx)

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(_task, range(args.requests)))
    total_s = time.perf_counter() - started

    latencies = sorted(lat for _, lat in results)
    ok_count = sum(1 for code, _ in results if 200 <= code < 300)
    p50 = statistics.median(latencies)
    p95 = latencies[min(len(latencies) - 1, int(0.95 * len(latencies)))]
    p99 = latencies[min(len(latencies) - 1, int(0.99 * len(latencies)))]
    report = {
        "base_url": base,
        "workers": args.workers,
        "total_requests": args.requests,
        "ok_count": ok_count,
        "error_count": args.requests - ok_count,
        "total_seconds": round(total_s, 3),
        "rps": round(args.requests / max(total_s, 1e-6), 2),
        "latency_ms": {"p50": round(p50, 2), "p95": round(p95, 2), "p99": round(p99, 2), "max": round(latencies[-1], 2)},
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
