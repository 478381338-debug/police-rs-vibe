"""公网暴露面检查：确认只有 /api/health 可匿名访问，数据/对话/MCP 均需鉴权。

只读 GET/POST 空请求，不携带任何令牌；不修改远端状态。
用法：
    .venv\\Scripts\\python.exe scripts/check_public_exposure.py
    .venv\\Scripts\\python.exe scripts/check_public_exposure.py --base-url https://...
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "outputs" / "比赛方案" / "方案4_公网加固"
DEFAULT_BASE = "https://police-yantai-ai.tailcda52b.ts.net"

# (method, path, body, 期望状态码集合, 说明)
CHECKS = [
    ("GET", "/api/health", None, {200}, "基础探活：允许匿名"),
    ("GET", "/", None, {401, 303}, "站点首页：必须回到口令页"),
    ("GET", "/api/yantai/events", None, {401}, "事件数据：必须登录"),
    ("GET", "/api/cases", None, {401}, "案件数据：必须登录"),
    ("GET", "/api/agent/me", None, {401}, "Agent 身份：必须令牌/会话"),
    ("GET", "/api/mcp/health", None, {401}, "MCP 健康：必须 Bearer"),
    ("POST", "/api/agent/chat", {"message": "ping"}, {401}, "Agent 对话：必须令牌/会话"),
    ("POST", "/api/agent/tool", {"name": "get_platform_health", "arguments": {}}, {401},
     "工具直调：必须令牌/会话"),
    ("POST", "/api/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
     {401}, "远程 MCP：必须 Bearer"),
]


def probe(base: str, method: str, path: str, body: dict | None) -> dict:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + path, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    # 公网暴露检查必须直连：本机代理会改写 TLS 导致误判。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=15) as response:
            status = int(getattr(response, "status", 0) or 0)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
    except Exception as exc:  # noqa: BLE001 - 探针要把失败落盘
        return {"status": 0, "error": str(exc)}
    return {"status": status}


def main() -> int:
    parser = argparse.ArgumentParser(description="公网暴露面检查")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    args = parser.parse_args()

    results = []
    ok_all = True
    for method, path, body, expected, note in CHECKS:
        result = probe(args.base_url, method, path, body)
        passed = result.get("status") in expected
        ok_all = ok_all and passed
        results.append({
            "method": method, "path": path, "note": note,
            "expected": sorted(expected), "actual": result.get("status"),
            "pass": passed, "error": result.get("error"),
        })
        print(f"{'PASS' if passed else 'FAIL'} {method:4s} {path:28s} -> {result.get('status')} (期望 {sorted(expected)})")

    report = {
        "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "base_url": args.base_url,
        "ok": ok_all,
        "results": results,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    target = OUT / f"exposure_check_{stamp}.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n证据文件：{target}")
    return 0 if ok_all else 2


if __name__ == "__main__":
    raise SystemExit(main())