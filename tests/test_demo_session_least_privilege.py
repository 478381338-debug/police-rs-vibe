"""T05 回归测试：本地演示模式 gate-login 默认最低必要权限 reviewer，生产关闭演示模式仍 403。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi.testclient import TestClient


def test_gate_login_defaults_to_reviewer_in_demo_mode(monkeypatch):
    monkeypatch.delenv("POLICE_WEB_USER", raising=False)
    monkeypatch.delenv("POLICE_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("POLICE_GATE_USER", raising=False)
    monkeypatch.setenv("POLICE_DEMO_MODE", "1")
    from app.main import app

    client = TestClient(app)
    r = client.post("/api/auth/gate-login")
    assert r.status_code == 200, r.text
    user = r.json()["user"]
    assert user["role"] == "reviewer", f"本地演示默认角色应为最低必要权限 reviewer，实际为 {user['role']}"
    assert user["username"] == "reviewer"


def test_gate_login_refuses_when_demo_and_gate_disabled(monkeypatch):
    monkeypatch.delenv("POLICE_WEB_USER", raising=False)
    monkeypatch.delenv("POLICE_WEB_PASSWORD", raising=False)
    monkeypatch.setenv("POLICE_DEMO_MODE", "0")
    from app.main import app

    client = TestClient(app)
    r = client.post("/api/auth/gate-login")
    assert r.status_code == 403


def test_demo_session_helper_and_page_wiring():
    root = Path(__file__).resolve().parents[1]
    assert (root / "web" / "demo-session.js").is_file(), "缺少统一演示会话模块 web/demo-session.js"
    audit_html = (root / "web" / "yantai-audit.html").read_text(encoding="utf-8")
    review_html = (root / "web" / "yantai-review.html").read_text(encoding="utf-8")
    assert "demo-session.js" in audit_html, "yantai-audit.html 未接入 demo-session.js"
    assert "demo-session.js" in review_html, "yantai-review.html 未接入 demo-session.js"
    assert "AgentArts" not in audit_html, "yantai-audit.html 仍残留旧品牌名 AgentArts"
