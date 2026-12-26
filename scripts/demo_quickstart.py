"""评委一键受控隔离复现入口：检查环境 → 预检端口 → 建隔离实例 → 持续消费日志启动并校验实例 ID → 可选跑核心评测。

用法：
    python scripts/demo_quickstart.py --verify-only --run-eval
    python scripts/demo_quickstart.py --port 8000
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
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

_SENSITIVE_PATTERNS = (
    re.compile(r"(?i)(POLICE_DEMO_PASSWORD_[A-Z]+\s*[=:]\s*)(\S+)"),
    re.compile(r"(?i)(^\s*(?:admin|commander|officer|reviewer)\s*/\s*)(\S+)"),
    re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*)(\S+)"),
)


def redact_sensitive_line(line: str) -> str:
    """脱敏可能包含临时口令/凭据的日志行。"""
    out = line
    for pat in _SENSITIVE_PATTERNS:
        out = pat.sub(r"\1<REDACTED>", out)
    return out


def is_port_available(host: str, port: int) -> bool:
    """预检回环端口是否空闲；占用时不连接旧服务，也不终止外部进程。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


class BoundedRedactedLog:
    """持续消费子进程 stdout/stderr 管道的有界脱敏缓存，避免 PIPE 写满死锁。"""

    def __init__(self, stream, maxlen: int = 200, echo_stream=None, echo_raw: bool = False):
        self._stream = stream
        self._lines: collections.deque[str] = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._echo_stream = echo_stream
        self._echo_raw = echo_raw
        self._thread = threading.Thread(target=self._run, name="demo-log-drain", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:
            for raw in iter(self._stream.readline, ""):
                cleaned = raw.rstrip("\r\n")
                redacted = redact_sensitive_line(cleaned)
                with self._lock:
                    self._lines.append(redacted)
                if self._echo_stream is not None:
                    self._echo_stream.write((cleaned if self._echo_raw else redacted) + "\n")
                    self._echo_stream.flush()
        except Exception:
            pass

    def tail(self, n: int = 30) -> list[str]:
        with self._lock:
            return list(self._lines)[-n:]

    def join(self, timeout: float = 2.0) -> None:
        self._thread.join(timeout=timeout)


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    """只回收本次启动的子进程树，避免孤儿进程占端口。"""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    except Exception:
        pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
            )
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_status(url: str, timeout: float = 8.0) -> tuple[int, str]:
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(url, timeout=timeout) as resp:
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


def _run_eval_suite(py: str, env: dict, out_dir: Path) -> tuple[dict, dict]:
    """运行统一隔离实例下的全部核心评测，并通过 demo_context 聚合硬/软门禁。"""
    import demo_context as dc

    eval_summary: dict = {}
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
        ("challenge24", [py, "scripts/run_challenge24_eval.py", "--out", str(out_dir / "challenge24.md"), "--json-out", str(out_dir / "challenge24.json")]),
    ]
    for name, cmd in cmds:
        sub_env = env.copy()
        if name == "core_pytest":
            for k in list(sub_env):
                if k.startswith("POLICE_DEMO_PASSWORD_"):
                    sub_env.pop(k, None)
        p = subprocess.run(cmd, cwd=str(ROOT), env=sub_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        tail = [redact_sensitive_line(ln) for ln in (p.stdout or "").strip().splitlines()[-4:]]
        eval_summary[name] = {"rc": p.returncode, "tail": tail}
        print(f"      [{'OK' if p.returncode == 0 else 'FAIL'}] {name}: {' | '.join(tail)}", flush=True)
    agg = dc.aggregate_eval_results(eval_summary, out_dir=out_dir)
    if agg["hard_failures"]:
        print(f"      [GATE FAIL] 硬门禁未通过: {'; '.join(agg['hard_failures'])}", flush=True)
    if agg["soft_gaps"]:
        print(f"      [NOTICE] 软指标低于内部目标: {'; '.join(agg['soft_gaps'])}", flush=True)
    return eval_summary, agg


def main() -> int:
    parser = argparse.ArgumentParser(description="生态警务遥感平台统一隔离启动与复现核验")
    parser.add_argument("--port", type=int, default=8019)
    parser.add_argument("--instance-dir", default="")
    parser.add_argument("--run-eval", action="store_true", help="在同一隔离实例和口令下执行核心回归与三项评测")
    parser.add_argument("--verify-only", action="store_true", help="验证路由与评测后自动退出服务（不输出临时口令）")
    parser.add_argument("--report", default="", help="输出 JSON 核验报告路径")
    parser.add_argument("--export-eval-dir", default="", help="清理临时实例前导出评测报告与明细的目录")
    args = parser.parse_args()

    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import demo_context as dc

    host = "127.0.0.1"
    if not is_port_available(host, args.port):
        print(f"错误：端口 {host}:{args.port} 已被占用，请更换空闲端口（未连接或终止旧进程）。", file=sys.stderr, flush=True)
        return 2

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

    env, instance_id, passwords = dc.build_isolated_env(instance, suppress_banner_passwords=True)

    print(f"[1/5] 环境与数据清单检查 (python={sys.version.split()[0]}, instance_id={instance_id})", flush=True)
    mf = _check_manifest()
    print(f"      manifest: {mf}", flush=True)

    print(f"[2/5] 初始化单一受控隔离实例: {instance}", flush=True)
    seed_proc = dc.seed_instance(py, env)
    if seed_proc.returncode != 0:
        err_tail = "\n".join(redact_sensitive_line(ln) for ln in (seed_proc.stderr or seed_proc.stdout).splitlines()[-20:])
        print(err_tail, file=sys.stderr, flush=True)
        if cleanup and args.verify_only:
            shutil.rmtree(instance, ignore_errors=True)
        return seed_proc.returncode

    print(f"[3/5] 启动隔离 Web 服务 ({host}:{args.port}, instance_id={instance_id})", flush=True)
    srv = subprocess.Popen(
        [py, str(ROOT / "scripts" / "local_demo.py"), "--host", host, "--port", str(args.port), "--instance-dir", str(instance), "--no-seed"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    # 持续消费 stdout/stderr，避免 PIPE 写满阻塞服务；自动模式绝不输出原始口令
    drain = BoundedRedactedLog(srv.stdout, maxlen=200, echo_stream=None, echo_raw=False)
    drain.start()

    route_results: list[dict] = []
    health_data: dict = {}
    eval_summary: dict = {}
    exit_code = 1
    try:
        base = f"http://{host}:{args.port}"
        ready = False
        for _ in range(60):
            if srv.poll() is not None:
                err_tail = "\n".join(drain.tail(25))
                print(f"服务启动后提前退出 (rc={srv.returncode})：\n{err_tail}", file=sys.stderr, flush=True)
                return 3
            code, body = _http_status(base + "/api/health", timeout=2.0)
            if code == 200:
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = {}
                if parsed.get("instance_id") == instance_id:
                    health_data = parsed
                    ready = True
                    break
                if parsed.get("instance_id") and parsed.get("instance_id") != instance_id:
                    print(f"错误：端口 {host}:{args.port} 响应了不匹配的 instance_id ({parsed.get('instance_id')} != {instance_id})", file=sys.stderr, flush=True)
                    return 4
            time.sleep(0.35)
        if not ready:
            err_tail = "\n".join(drain.tail(25))
            print(f"服务未能按时就绪：\n{err_tail}", file=sys.stderr, flush=True)
            return 2

        print("[4/5] 核验核心页面与旧路由兼容跳转", flush=True)
        for path, exp_code in CORE_ROUTES:
            code, _ = _http_status(base + path, timeout=8.0)
            ok = code == exp_code
            route_results.append({"path": path, "expected": exp_code, "actual": code, "ok": ok})
            print(f"      [{'OK' if ok else 'FAIL'}] {path:18s} -> {code} (expected {exp_code})", flush=True)

        eval_agg: dict = {}
        if args.run_eval:
            print("[5/5] 在同一隔离实例与账号下执行核心评测", flush=True)
            eval_summary, eval_agg = _run_eval_suite(py, env, instance / "eval_out")
            if args.export_eval_dir:
                copied = dc.export_eval_artifacts(instance / "eval_out", Path(args.export_eval_dir))
                print(f"      已导出脱敏评测结果 {copied} 项 -> {args.export_eval_dir}", flush=True)

        report = {
            "python": sys.version.split()[0],
            "instance_id": instance_id,
            "instance_dir": str(instance),
            "manifest": mf,
            "health": health_data,
            "routes": route_results,
            "eval": eval_summary,
            "eval_aggregate": eval_agg,
            "log_tail": drain.tail(20),
            "all_routes_ok": all(r["ok"] for r in route_results),
            "all_eval_ok": bool(eval_agg.get("hard_gates_ok")) if eval_agg else None,
        }
        if args.report:
            rp = Path(args.report)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        all_ok = all(r["ok"] for r in route_results) and (not eval_agg or bool(eval_agg.get("hard_gates_ok")))
        exit_code = 0 if all_ok else 1

        if not args.verify_only:
            # 仅交互启动在终端显示一次临时口令，绝不写入日志或报告
            print("\n本次临时演示口令（仅当前交互终端显示一次，退出即失效）：", flush=True)
            for role, pw in passwords.items():
                print(f"  {role:9s} / {pw}", flush=True)
            print(f"\n服务保持运行: http://{host}:{args.port}/judge  （按 Ctrl+C 结束）", flush=True)
            try:
                while srv.poll() is None:
                    time.sleep(0.5)
                if srv.returncode not in (0, None):
                    print(f"服务异常退出 (rc={srv.returncode})：\n" + "\n".join(drain.tail(20)), file=sys.stderr, flush=True)
                    exit_code = srv.returncode or 1
            except KeyboardInterrupt:
                print("\n收到中断信号，正在回收本次服务进程...", flush=True)
                exit_code = 0
    finally:
        _terminate_process_tree(srv)
        if srv.stdout is not None:
            try:
                srv.stdout.close()
            except Exception:
                pass
        drain.join(timeout=2.0)
        if cleanup and args.verify_only:
            shutil.rmtree(instance, ignore_errors=True)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
