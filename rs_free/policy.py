"""T02 零费用放行规则、来源白名单和请求账本。

所有网络请求必须先通过 FreeOnlyPolicy；策略拒绝时不触发任何 socket 连接。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .util import append_jsonl, disk_free_bytes, now_iso, sha256_text

DEFAULT_POLICY: dict[str, Any] = {
    "free_only": True,
    "max_incremental_cost_cny": 0,
    "cost_unknown": "block",
    "commercial_fallback": False,
    "requester_pays": False,
    "use_paid_credits_or_trials": False,
    "use_metered_network": False,
    "remote_llm": False,
    "remote_compute_jobs": False,
    "cloud_write_or_egress": False,
    "auto_subscribe": False,
    "auto_purchase": False,
    "automatic_account_creation": False,
    "allowed_source_modes": ["local", "anonymous_public", "verified_free_login"],
    "default_concurrency_per_host": 1,
    "max_attempts_per_asset_per_source": 3,
    "daily_download_limit_bytes": 5368709120,
    "minimum_free_disk_bytes": 10737418240,
    "max_pages_per_search": 20,
    "max_followup_cycles_per_gap": 3,
    "allow_production_write": False,
    "network_conditions_known": False,
}

# 来源登记：每项写明允许主机、认证模式、许可和免费依据。
PROVIDERS: dict[str, dict[str, Any]] = {
    "local": {
        "allowed_hosts": [],
        "source_mode": "local",
        "license_url": "local",
        "permitted_use": "只读本地审计与隔离输出",
        "free_basis": "本地文件，无增量费用",
    },
    "earth_search": {
        "allowed_hosts": [
            "earth-search.aws.element84.com",
            "sentinel-cogs.s3.us-west-2.amazonaws.com",
        ],
        "source_mode": "anonymous_public",
        "license_url": "https://registry.opendata.aws/sentinel-2-l2a-cogs/",
        "permitted_use": "Copernicus Sentinel 公开开放数据，匿名读取",
        "free_basis": "AWS Open Data 公开桶，无 Requester Pays",
        "max_rate": "1 req/s, 并发 1",
    },
    "mpc": {
        "allowed_hosts": [
            "planetarycomputer.microsoft.com",
            "sentinel2l2a01.blob.core.windows.net",
            "planetarycomputer.projects.azureedge.net",
            "elevationeuwest.blob.core.windows.net",
            "ai4edataeuwest.blob.core.windows.net",
            "sentinel1euwestrtc.blob.core.windows.net",
            "landsateuwest.blob.core.windows.net",
        ],
        "source_mode": "anonymous_public",
        "license_url": "https://planetarycomputer.microsoft.com/docs/",
        "permitted_use": "Microsoft Planetary Computer 公共 STAC 与公开资产（S2/S1-RTC/GLO-30/JRC-GSW/Landsat）",
        "free_basis": "公开目录与匿名/SDK 短时免费签名，不设付费密钥",
        "max_rate": "1 req/s, 并发 1",
    },
    "open_meteo_flood": {
        "allowed_hosts": [],
        "source_mode": "restricted_terms",
        "license_url": "https://open-meteo.com/en/terms",
        "permitted_use": "商业/未核实警务业务用途默认停用",
        "free_basis": "条款未核实，发送前阻断",
    },
    "cdse_odata": {
        "allowed_hosts": [
            "catalog.dataspace.copernicus.eu",
            "download.dataspace.copernicus.eu",
        ],
        "source_mode": "verified_free_login",
        "license_url": "https://documentation.dataspace.copernicus.eu/APIs/OData.html",
        "permitted_use": "已有免费 CDSE 账号下载 Sentinel 公开产品",
        "free_basis": "仅已有免费账号；无登录时不发起下载",
        "requires_free_login": True,
    },
    "paid_api": {
        "allowed_hosts": [],
        "source_mode": "paid_or_unknown",
        "license_url": "",
        "permitted_use": "禁止",
        "free_basis": "非免费",
    },
    "requester_pays": {
        "allowed_hosts": [],
        "source_mode": "paid_or_unknown",
        "license_url": "",
        "permitted_use": "禁止",
        "free_basis": "Requester Pays 产生费用",
    },
    "unknown": {
        "allowed_hosts": [],
        "source_mode": "unknown",
        "license_url": "",
        "permitted_use": "费用未知，阻断",
        "free_basis": "unknown",
    },
}

# 明确禁止的计费/试用/超额触发字段
DENY_FLAGS = (
    "paid", "trial", "credits", "requester_pays", "metered", "subscription",
    "auto_purchase", "cloud_job", "remote_llm", "remote_compute",
)


@dataclass
class PolicyDecision:
    allowed: bool
    provider: str
    operation: str
    host: str
    url_hash: str
    reason: str
    basis: str = ""
    auth_mode: str = ""
    estimated_cost_cny: float = 0.0
    bytes_estimate: int = 0
    blocks_network: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sanitize_url(url: str) -> str:
    """移除 query/签名参数，避免临时 SAS 或 token 写入日志/账本。"""
    if not url:
        return ""
    p = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def load_auditable_policy_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """从可审计配置文件加载策略覆盖；未配置时保持 network_conditions_known=False。"""
    if not config_path:
        return {}
    p = Path(config_path)
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return dict(data) if isinstance(data, dict) else {}


class FreeOnlyPolicy:
    def __init__(self, overrides: dict[str, Any] | None = None,
                 ledger_path: str | Path | None = None,
                 root: str | Path | None = None,
                 free_login_available: bool = False,
                 budget_path: str | Path | None = None,
                 config_path: str | Path | None = None):
        self.rules = dict(DEFAULT_POLICY)
        cfg_ov = load_auditable_policy_config(config_path)
        if cfg_ov:
            self.rules.update(cfg_ov)
        if overrides:
            self.rules.update(overrides)
        self.providers = {k: dict(v) for k, v in PROVIDERS.items()}
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self.budget_path = Path(budget_path) if budget_path else (
            self.ledger_path.with_name("budget_state.json") if self.ledger_path else None
        )
        self.root = Path(root) if root else Path.cwd()
        self.free_login_available = free_login_available
        self.daily_bytes_used = 0
        self.reserved_bytes = 0
        self.host_last_request: dict[str, float] = {}
        # 跨进程/重启持久化当日已传输字节
        today = now_iso()[:10]
        if self.budget_path and self.budget_path.is_file():
            try:
                bdoc = json.loads(self.budget_path.read_text(encoding="utf-8"))
                if bdoc.get("date") == today:
                    self.daily_bytes_used = max(0, int(bdoc.get("daily_bytes_used") or 0))
            except Exception:  # noqa: BLE001
                pass
        if self.ledger_path and self.ledger_path.is_file():
            ledger_sum = 0
            try:
                for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    ts = str(row.get("timestamp") or "")[:10]
                    if ts == today and row.get("transfer_bytes"):
                        ledger_sum += max(0, int(row.get("transfer_bytes") or 0))
                self.daily_bytes_used = max(self.daily_bytes_used, ledger_sum)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- ledger ----------------
    def _ledger(self, decision: PolicyDecision, **extra: Any) -> None:
        if not self.ledger_path:
            return
        row = {
            "timestamp": now_iso(),
            "provider": decision.provider,
            "host": decision.host,
            "operation": decision.operation,
            "url_hash": decision.url_hash,
            "allowed": decision.allowed,
            "reason": decision.reason,
            "cost_basis": decision.basis,
            "estimated_cost_cny": decision.estimated_cost_cny,
            "auth_mode": decision.auth_mode,
            "bytes_estimate": decision.bytes_estimate,
        }
        row.update(extra)
        append_jsonl(self.ledger_path, row)

    # ---------------- checks ----------------
    def check(self, provider: str, operation: str, url: str = "",
              *, auth_mode: str | None = None, cost_cny: float | None = 0.0,
              cost_known: bool = True, flags: list[str] | None = None,
              bytes_estimate: int = 0, redirect_from: str = "",
              **extra: Any) -> PolicyDecision:
        clean_url = _sanitize_url(url)
        url_hash = sha256_text(clean_url)[:16] if clean_url else ""
        parsed = urllib.parse.urlparse(url) if url else None
        host = ((parsed.hostname or "").rstrip(".")).lower() if parsed else ""
        scheme = (parsed.scheme or "").lower() if parsed else ""

        def deny(reason: str, basis: str = "") -> PolicyDecision:
            d = PolicyDecision(False, provider, operation, host, url_hash,
                               reason, basis, auth_mode or "", 0.0,
                               bytes_estimate)
            self._ledger(d, **extra)
            return d

        if provider not in self.providers:
            return deny("unknown_provider", "来源未登记，费用与许可未知")
        info = self.providers[provider]
        if provider != "local" and not self.rules.get("network_conditions_known", False):
            return deny("network_conditions_unknown",
                        "未确认本地固定网络/非按量计费，禁止自动联网")
        mode = auth_mode or info.get("source_mode") or "unknown"
        if not self.rules.get("free_only", True):
            return deny("policy_not_free_only", "free_only 关闭时禁止网络")
        if cost_cny is not None and cost_cny > self.rules["max_incremental_cost_cny"]:
            return deny("paid_request_blocked", f"估算费用 {cost_cny} > 0")
        if not cost_known or cost_cny is None:
            return deny("cost_unknown_blocked", "费用未知，发送前阻断")
        for flag in flags or []:
            if flag in DENY_FLAGS:
                return deny(f"flag_blocked:{flag}", "计费/试用/Requester Pays 标记")
        if provider == "requester_pays":
            return deny("requester_pays_blocked", "Requester Pays 会产生流量费用")
        if provider == "paid_api":
            return deny("paid_source_blocked", "付费接口")
        if info.get("source_mode") == "paid_or_unknown":
            return deny("provider_paid_or_unknown", "来源标记为非免费")
        if mode not in self.rules["allowed_source_modes"]:
            return deny("auth_mode_blocked", f"认证模式 {mode} 不允许")
        if info.get("requires_free_login") and not self.free_login_available:
            return deny("free_login_unavailable", "缺少已确认免费登录，不收集凭据")
        if provider != "local":
            if not url:
                return deny("missing_url", "网络请求缺少 URL")
            if scheme != "https":
                return deny("non_https_blocked", "仅允许 TLS/HTTPS")
            if host not in info.get("allowed_hosts", []):
                return deny("host_not_allowlisted", f"主机 {host} 不在来源白名单")
            if redirect_from and redirect_from.lower() != host:
                allowed = {h.lower() for h in info.get("allowed_hosts", [])}
                if host not in allowed:
                    return deny("redirect_host_blocked",
                                f"跨域跳转 {redirect_from} -> {host} 未放行")
            daily_limit = self.rules.get("daily_download_limit_bytes")
            if daily_limit is None or int(daily_limit) <= 0:
                return deny("daily_quota_unknown_paused", "日流量额度未知或未配置，暂停外发")
            remaining = int(daily_limit) - self.daily_bytes_used - self.reserved_bytes
            if bytes_estimate > remaining:
                return deny("daily_download_limit", "超过每日下载字节上限")
            if disk_free_bytes(self.root) < self.rules["minimum_free_disk_bytes"]:
                return deny("disk_below_reserve", "剩余磁盘低于最低保留")
        if self.rules.get("use_metered_network"):
            return deny("metered_network_blocked", "计费网络")
        d = PolicyDecision(True, provider, operation, host, url_hash,
                           "allowed_by_policy",
                           info.get("free_basis", ""), mode, 0.0,
                           bytes_estimate)
        self._ledger(d, **extra)
        return d

    def authorize_url(self, url: str, provider: str, operation: str,
                      **kwargs: Any) -> PolicyDecision:
        return self.check(provider, operation, url, **kwargs)

    # ---------------- guarded transport ----------------
    def open_url(self, url: str, provider: str, operation: str,
                 *, headers: dict[str, str] | None = None,
                 timeout: float = 30.0, data: bytes | None = None,
                 method: str | None = None, **kwargs: Any):
        """经策略检查后打开 URL；每次重定向逐跳校验主机。"""
        decision = self.authorize_url(url, provider, operation, **kwargs)
        if not decision.allowed:
            raise PermissionError(f"policy blocked: {decision.reason}")
        req_headers = {"User-Agent": "yantai-rs-free/1.0"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, headers=req_headers,
                                     method=method)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):
                from urllib.parse import urljoin
                target = urljoin(req.full_url, newurl)
                d = self.authorize_url(target, provider, operation,
                                       redirect_from=urllib.parse.urlparse(
                                           req.full_url).hostname or "",
                                       **kwargs)
                if not d.allowed:
                    raise PermissionError(
                        f"policy blocked redirect: {d.reason} -> {target}")
                return super().redirect_request(req, fp, code, msg, hdrs, target)

        opener = urllib.request.build_opener(_NoRedirect)
        resp = opener.open(req, timeout=timeout)
        final_host = (urllib.parse.urlparse(resp.geturl()).hostname or "").lower()
        allowed = {h.lower() for h in self.providers[provider]["allowed_hosts"]}
        if provider != "local" and final_host not in allowed:
            resp.close()
            raise PermissionError(f"final host not allowed: {final_host}")
        return resp

    def _persist_budget(self) -> None:
        if not self.budget_path:
            return
        try:
            self.budget_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.budget_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "date": now_iso()[:10],
                "daily_bytes_used": int(self.daily_bytes_used),
                "reserved_bytes": int(self.reserved_bytes),
                "updated_at": now_iso(),
            }, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.budget_path)
        except Exception:  # noqa: BLE001
            pass

    def reserve_bytes(self, provider: str, operation: str, url: str,
                      bytes_estimate: int) -> PolicyDecision:
        """请求前校验并预留字节额度；失败/结束后由 record_transfer 释放。"""
        d = self.authorize_url(url, provider, operation, bytes_estimate=max(0, int(bytes_estimate)))
        if d.allowed and provider != "local":
            self.reserved_bytes += max(0, int(bytes_estimate))
            self._persist_budget()
        return d

    def release_reserved(self, bytes_estimate: int) -> None:
        self.reserved_bytes = max(0, self.reserved_bytes - max(0, int(bytes_estimate)))
        self._persist_budget()

    def record_transfer(self, provider: str, operation: str, url: str,
                        bytes_count: int, status: str = "ok",
                        note: str = "", reserved_estimate: int = 0) -> None:
        if reserved_estimate > 0:
            self.reserved_bytes = max(0, self.reserved_bytes - int(reserved_estimate))
        self.daily_bytes_used += max(0, int(bytes_count))
        self._persist_budget()
        clean_url = _sanitize_url(url)
        if not self.ledger_path:
            return
        append_jsonl(self.ledger_path, {
            "timestamp": now_iso(), "provider": provider, "operation": operation,
            "url_hash": sha256_text(clean_url)[:16] if clean_url else "",
            "status": status, "transfer_bytes": int(bytes_count),
            "note": note, "estimated_cost_cny": 0.0,
        })

    def block_before_network(self, provider: str, operation: str, url: str,
                             **kwargs: Any) -> PolicyDecision:
        """测试与调度器用：返回拒绝裁决，调用方不得发送请求。"""
        return self.authorize_url(url, provider, operation, **kwargs)
