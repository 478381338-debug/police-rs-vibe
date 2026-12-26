"""T02 回归测试：demo_quickstart 进程生命周期、管道消费、端口冲突、敏感行脱敏与实例 ID 校验。"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_quickstart_has_pipe_consumer_and_redaction():
    import demo_quickstart as dq

    assert hasattr(dq, "redact_sensitive_line"), "缺少敏感行脱敏函数 redact_sensitive_line"
    assert hasattr(dq, "is_port_available"), "缺少端口空闲预检函数 is_port_available"
    assert hasattr(dq, "BoundedRedactedLog"), "缺少有界脱敏日志消费器 BoundedRedactedLog"
    line = "  reviewer  / AbCd1234EfGh"
    redacted = dq.redact_sensitive_line(line)
    assert "AbCd1234EfGh" not in redacted
    pw_line = "POLICE_DEMO_PASSWORD_ADMIN=SuperSecret123"
    assert "SuperSecret123" not in dq.redact_sensitive_line(pw_line)


def test_quickstart_fails_on_occupied_port(tmp_path: Path):
    """端口已被占用时应非零退出，不得误连旧服务或终止外部进程。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        p = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "demo_quickstart.py"),
                "--port",
                str(port),
                "--verify-only",
                "--instance-dir",
                str(tmp_path / "inst"),
                "--report",
                str(tmp_path / "report.json"),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert p.returncode != 0, "端口占用时 demo_quickstart 必须返回非零"
        assert "占用" in (p.stdout + p.stderr) or "port" in (p.stdout + p.stderr).lower()
    finally:
        sock.close()


def test_quickstart_verify_only_no_password_leak_and_health_instance_id(tmp_path: Path):
    """非交互核验模式不得泄露临时口令，且健康接口需回传匹配 instance_id。"""
    port = _free_port()
    report_path = tmp_path / "report.json"
    p = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "demo_quickstart.py"),
            "--port",
            str(port),
            "--verify-only",
            "--instance-dir",
            str(tmp_path / "inst"),
            "--report",
            str(report_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert p.returncode == 0, f"verify-only failed: {p.stdout}\n{p.stderr}"
    combined = p.stdout + "\n" + p.stderr
    assert "POLICE_DEMO_PASSWORD_" not in combined
    assert "本次临时演示口令" not in combined
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report.get("instance_id"), "report 缺少 instance_id"
    assert report["health"].get("instance_id") == report["instance_id"], "health.instance_id 与启动器不匹配"
    # 退出后端口必须已释放
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", port))
