"""评委一键受控隔离复现入口：检查环境 → 建隔离实例 → 初始化种子 → 启动并验证路由 → 可选跑核心评测。

用法：
    python scripts/demo_quickstart.py --verify-only --run-eval
    python scripts/demo_quickstart.py --port 8000 --serve
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CORE_ROUTES = [
    ("/api/health", 200),
    ("/judge", 200),
    ("/yantai", 200),
    ("/yantai/p07", 200),
    ("/p07-sandbox", 307),
    ("/yantai/audit", 200),
    ("/yantai-audit", 307),
    ("/yantai/review", 200),
    ("/agent", 200),
    ("/river-joint", 200),
    ("/workspace", 200),
    ("/aircase", 200),
    ("/m", 200),
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_status(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(url, timeout=8) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            return resp.status, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="ignore")
    except Exception as exc:
        return 0, str(exc)


def _check_manifest() -> dict:
    manifest = ROOT / "data" / "eval_fixtures" / "minimal_eval_manifest.json"
    if not manifest.is_file():
        return {"present": False, "count": 0, "missing": 0}
    data = json.loads(manifest.read_text(encoding="utf-8"))
    files = data.get("files") if isinstance(data, dict) else data
    paths = [f["path"] if isinstance(f, dict) else f for f in (files or [])]
    missing = [p for p in paths if not (ROOT / p).is_file()]
    return {"present": True, "count": len(paths), "missing": len(missing), "sample_missing": missing[:5]}


def main() -> int:
    parser = argparse.ArgumentParser(description="生态警务遥感平台统一隔离启动与复现核验")
    parser.add_argument("--port", type=int, default=8019)
    parser.add_argument("--instance-dir", default="")
    parser.add_argument("--run-eval", action="store_true", help="在同一隔离实例和口令下执行核心回归与三项评测")
    parser.add_argument("--verify-only", action="store_true", help="验证路由与评测后自动退出服务")
    parser.add_argument("--report", default="", help="输出 JSON 核验报告路径")
    args = parser.parse_args()

    py = sys.executable
    if args.instance_dir:
        instance = Path(args.instance_dir).resolve()
        instance.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        tmp_root = ROOT / ".tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        instance = Path(tempfile.mkdtemp(prefix="police-quickstart-", dir=str(tmp_root)))
        cleanup = True

    env = os.environ.copy()
    env["POLICE_INSTANCE_DIR"] = str(instance)
    env["POLICE_DEMO_MODE"] = "1"
    env["POLICE_AGENT_LLM_ENABLED"] = "0"
    env["PYTHONUTF8"] = "1"
    for role in ("admin", "commander", "officer", "reviewer"):
        key = f"POLICE_DEMO_PASSWORD_{role.upper()}"
        if not env.get(key):
            env[key] = secrets.token_urlsafe(9)

    print(f"[1/5] 环境与数据清单检查 (python={sys.version.split()[0]})", flush=True)
    mf = _check_manifest()
    print(f"      manifest: {mf}", flush=True)

    print(f"[2/5] 初始化单一受控隔离实例: {instance}", flush=True)
    seed_proc = subprocess.run([py, str(ROOT / "scripts" / "seed_material_demo.py")], cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if seed_proc.returncode != 0:
        print(seed_proc.stderr, file=sys.stderr)
        return seed_proc.returncode

    print(f"[3/5] 启动隔离 Web 服务 (127.0.0.1:{args.port}, 已跳过二次种子覆盖)", flush=True)
    srv = subprocess.Popen(
        [py, str(ROOT / "scripts" / "local_demo.py"), "--host", "127.0.0.1", "--port", str(args.port), "--instance-dir", str(instance), "--no-seed"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )

    route_results = []
    health_data = {}
    eval_summary = {}
    try:
        base = f"http://127.0.0.1:{args.port}"
        ready = False
        for _ in range(45):
            code, body = _http_status(base + "/api/health")
            if code == 200:
                health_data = json.loads(body)
                ready = True
                break
            time.sleep(0.5)
        if not ready:
            print("服务未能按时就绪", file=sys.stderr)
            return 2

        print("[4/5] 核验核心页面与旧路由兼容跳转", flush=True)
        for path, exp_code in CORE_ROUTES:
            code, _ = _http_status(base + path)
            ok = code == exp_code
            route_results.append({"path": path, "expected": exp_code, "actual": code, "ok": ok})
            print(f"      [{'OK' if ok else 'FAIL'}] {path:18s} -> {code} (expected {exp_code})", flush=True)

        if args.run_eval:
            print("[5/5] 在同一隔离实例与账号下执行核心评测", flush=True)
            out_dir = instance / "eval_out"
            out_dir.mkdir(parents=True, exist_ok=True)
            cmds = [
                ("core_pytest", [py, "-m", "pytest",
                                 "tests/test_eval_truth.py", "tests/test_eval_scoring.py",
                                 "tests/test_b_reasoning_gate.py", "tests/test_material_impact.py",
                                 "tests/test_review_counterfactual.py", "tests/test_mcp_and_legal.py", "-q"]),
                ("ablation_57", [py, "tools/eval_ablation.py", "--inject-faults", "--out", str(out_dir / "ablation_57.md")]),
                ("value20", [py, "scripts/run_review_value_eval.py", "--batch-dir", str(out_dir / "value20")]),
                ("replay_compute", [py, "scripts/run_material_impact_eval.py", "--stage", "compute", "--out", str(out_dir / "replay")]),
                ("replay_grade", [py, "scripts/run_material_impact_eval.py", "--stage", "grade", "--out", str(out_dir / "replay")]),
            ]
            for name, cmd in cmds:
                sub_env = env.copy()
                if name == "core_pytest":
                    for k in list(sub_env):
                        if k.startswith("POLICE_DEMO_PASSWORD_"):
                            sub_env.pop(k, None)
                p = subprocess.run(cmd, cwd=str(ROOT), env=sub_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
                tail = (p.stdout or "").strip().splitlines()[-3:]
                eval_summary[name] = {"rc": p.returncode, "tail": tail}
                print(f"      [{'OK' if p.returncode == 0 else 'FAIL'}] {name}: {' | '.join(tail)}", flush=True)

        report = {
            "python": sys.version.split()[0],
            "instance_dir": str(instance),
            "manifest": mf,
            "health": health_data,
            "routes": route_results,
            "eval": eval_summary,
            "all_routes_ok": all(r["ok"] for r in route_results),
            "all_eval_ok": all(v["rc"] == 0 for v in eval_summary.values()) if eval_summary else None,
        }
        if args.report:
            rp = Path(args.report)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        if not args.verify_only:
            print(f"\n服务保持运行: http://127.0.0.1:{args.port}/judge  （按 Ctrl+C 结束）", flush=True)
            try:
                srv.wait()
            except KeyboardInterrupt:
                pass
    finally:
        if srv.poll() is None:
            srv.terminate()
            try:
                srv.wait(timeout=5)
            except subprocess.TimeoutExpired:
                srv.kill()
        if cleanup and args.verify_only:
            shutil.rmtree(instance, ignore_errors=True)

    return 0 if all(r["ok"] for r in route_results) and (not eval_summary or all(v["rc"] == 0 for v in eval_summary.values())) else 1


if __name__ == "__main__":
    raise SystemExit(main())
