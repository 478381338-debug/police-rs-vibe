"""F07 云端脚本闸门：授权/目标/凭据/预算不满足时必须在网络调用前停止。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "eval_cloud_stage_e", ROOT / "scripts" / "eval_cloud_stage_e.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)

ITEMS = [{"id": "A", "question": "q"}, {"id": "B", "question": "q"}]


def _args(**overrides):
    base = {"expect_host": "", "max_calls": 10, "budget_cny": None,
            "unit_cost_cny": None}
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _runtime(monkeypatch):
    from app import agent_runtime

    monkeypatch.delenv("POLICE_F07_AUTHORIZED", raising=False)
    monkeypatch.setattr(agent_runtime, "runtime_base_url",
                        lambda: "https://isolated.example.com/runtimes/app/invocations")
    monkeypatch.setattr(agent_runtime, "remote_configured", lambda: True)
    return agent_runtime


def test_requires_explicit_authorization(monkeypatch, _runtime):
    ok, reason = MODULE._preflight(_args(), ITEMS)
    assert ok is False and "F07_AUTHORIZED" in reason


def test_missing_url_stops(monkeypatch, _runtime):
    monkeypatch.setenv("POLICE_F07_AUTHORIZED", "1")

    def boom():
        raise RuntimeError("未配置")

    monkeypatch.setattr(_runtime, "runtime_base_url", boom)
    ok, reason = MODULE._preflight(_args(), ITEMS)
    assert ok is False and "URL" in reason


def test_target_mismatch_stops(monkeypatch, _runtime):
    monkeypatch.setenv("POLICE_F07_AUTHORIZED", "1")
    ok, reason = MODULE._preflight(_args(expect_host="expected-host"), ITEMS)
    assert ok is False and "expect-host" in reason


def test_missing_credentials_stops(monkeypatch, _runtime):
    monkeypatch.setenv("POLICE_F07_AUTHORIZED", "1")
    monkeypatch.setattr(_runtime, "remote_configured", lambda: False)
    ok, reason = MODULE._preflight(_args(), ITEMS)
    assert ok is False and "凭据" in reason


def test_call_limit_and_budget_stop(monkeypatch, _runtime):
    monkeypatch.setenv("POLICE_F07_AUTHORIZED", "1")
    ok, reason = MODULE._preflight(_args(max_calls=1), ITEMS)
    assert ok is False and "max-calls" in reason
    ok, reason = MODULE._preflight(_args(budget_cny=1.0), ITEMS)
    assert ok is False and "unit-cost" in reason
    ok, reason = MODULE._preflight(
        _args(budget_cny=1.0, unit_cost_cny=0.6), ITEMS)
    assert ok is False and "预算" in reason


def test_all_conditions_pass(monkeypatch, _runtime):
    monkeypatch.setenv("POLICE_F07_AUTHORIZED", "1")
    ok, reason = MODULE._preflight(
        _args(expect_host="isolated", budget_cny=10.0, unit_cost_cny=1.0), ITEMS)
    assert ok is True and reason == ""


def test_masked_target_has_no_full_url():
    masked = MODULE._masked_target(
        "https://isolated.example.com/runtimes/app/invocations")
    assert masked["host"] == "isolated.example.com"
    assert "https://" not in str(masked)
    assert len(masked["digest"]) == 12
