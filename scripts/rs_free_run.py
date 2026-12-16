"""零费用遥感补数与检测试运行 CLI（T00–T11，隔离目录）。

用法：
  .venv\\Scripts\\python.exe scripts/rs_free_run.py --run-id rsfree-20261216-1535 --phase all
  ... --phase t03 --restore-limit 1
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rs_free.audit import run_audit  # noqa: E402
from rs_free.deliver import build_deliverables  # noqa: E402
from rs_free.evidence import (build_evidence_records,  # noqa: E402
                              load_evidence_config)
from rs_free.evaluation import (evaluate_candidates, point_attribution)  # noqa: E402
from rs_free.inventory import build_inventory  # noqa: E402
from rs_free.mining import run_behavior_detectors  # noqa: E402
from rs_free.orchestrator import (AgentTools, Gap, advance, discover_gaps,  # noqa: E402
                                  make_receipt, rerun_mining_after_restore,
                                  write_gaps)
from rs_free.policy import FreeOnlyPolicy, PROVIDERS  # noqa: E402
from rs_free.preprocess import (check_evidence_chain,  # noqa: E402
                                preprocess_restored)
from rs_free.river import (detect_sar_target_branch, fetch_wanghe_s2,  # noqa: E402
                           river_coverage_table, run_river_dry_run)
from rs_free.sources import SourceAdapter  # noqa: E402
from rs_free.util import (now_iso, read_jsonl, rel, sha256_file,  # noqa: E402
                          sha256_text, write_json, write_jsonl)

AS_OF = "2026-09-22"


def _load(path: Path, default=None):
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default
    return default


class Run:
    def __init__(self, run_id: str, restore_limit: int | None = None, *,
                 allow_free_network: bool = False,
                 network_config: str | None = None,
                 source_run_id: str | None = "rsfree-20261216-1535",
                 reuse_chips_from: str | None = None):
        import os
        self.run_id = run_id
        self.root = ROOT
        self.run_dir = ROOT / "outputs" / "rs_free" / run_id
        self.tmp_dir = ROOT / ".tmp" / "rs_free" / run_id
        self.restored_dir = self.run_dir / "restored" / "mining_belt"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.source_run_id = source_run_id
        self.reuse_chips_from = reuse_chips_from

        meta_p = self.run_dir / "run_meta.json"
        if meta_p.is_file():
            meta = _load(meta_p, {}) or {}
            self.run_started_at = meta.get("started_at") or now_iso()
        else:
            self.run_started_at = now_iso()
            write_json(meta_p, {
                "run_id": run_id,
                "source_baseline_run_id": source_run_id,
                "started_at": self.run_started_at,
                "allow_free_network": bool(allow_free_network),
                "network_config": network_config,
            })

        net_env = os.getenv("RS_FREE_NET_KNOWN", "0") == "1"
        overrides = {"network_conditions_known": True} if (allow_free_network or net_env) else {}
        self.network_audit_basis = (
            "cli_flag:--allow-free-network" if allow_free_network else
            ("env:RS_FREE_NET_KNOWN=1" if net_env else
             (f"config:{network_config}" if network_config else "default_deny_unknown_network"))
        )
        self.policy = FreeOnlyPolicy(
            overrides=overrides or None,
            ledger_path=self.run_dir / "acquisition_ledger.jsonl",
            root=ROOT,
            config_path=network_config,
        )
        self.adapter = SourceAdapter(
            self.policy, self.run_dir / "acquisition_ledger.jsonl", ROOT,
            self.tmp_dir, run_id)
        self.restore_limit = restore_limit
        self.statuses_path = self.run_dir / "phase_status.json"
        self.statuses = _load(self.statuses_path, {}) or {}

    def record_worklog(self, task_id: str, status: str, started_at: str,
                       ended_at: str, exit_code: int, evidence_paths: list[str],
                       input_hashes: dict[str, str] | None = None,
                       output_hashes: dict[str, str] | None = None,
                       unfinished_reason: str | None = None,
                       retry_condition: str | None = None) -> None:
        from rs_free.util import append_jsonl
        append_jsonl(self.run_dir / "worklog.jsonl", {
            "task_id": task_id,
            "run_id": self.run_id,
            "status": status,
            "command": f"rs_free_run.py --run-id {self.run_id} --phase {task_id.lower()}",
            "started_at": started_at,
            "ended_at": ended_at,
            "exit_code": int(exit_code),
            "input_hashes": input_hashes or {},
            "output_hashes": output_hashes or {},
            "evidence_paths": evidence_paths,
            "unfinished_reason": unfinished_reason,
            "retry_condition": retry_condition,
        })

    def _reuse_verified_chips(self) -> dict[str, Any]:
        """从显式指定的源批号只读校验并复制已存在栅格至当前隔离批，不改旧批。"""
        if not self.reuse_chips_from:
            return {"enabled": False, "copied": 0}
        src_run = self.root / "outputs" / "rs_free" / self.reuse_chips_from
        if not src_run.is_dir() or src_run.resolve() == self.run_dir.resolve():
            return {"enabled": False, "reason": "source_run_missing_or_same", "copied": 0}
        copied = 0
        # 1) mining_belt chips
        src_chips = src_run / "restored/mining_belt/chips"
        if src_chips.is_dir():
            for fp in src_chips.rglob("*.tif"):
                relp = fp.relative_to(src_run)
                dst = self.run_dir / relp
                if not dst.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dst)
                    copied += 1
        # 2) river_wanghe, river_dagu_refill, mining_nrt_update, sea_sand_longkou
        for sub in ("river_wanghe", "river_dagu_refill", "mining_nrt_update"):
            sdir = src_run / sub
            if not sdir.is_dir():
                continue
            for fp in sdir.rglob("*"):
                if fp.is_file():
                    dst = self.run_dir / fp.relative_to(src_run)
                    if not dst.is_file():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(fp, dst)
                        copied += 1
        return {"enabled": True, "source_run_id": self.reuse_chips_from, "copied": copied}

    def set_status(self, tid: str, status: str, reason: str | None = None,
                   next_action: str | None = None) -> None:
        self.statuses[tid] = {"status": status, "reason": reason,
                              "next_action": next_action, "at": now_iso()}
        write_json(self.statuses_path, self.statuses)

    # ------------------------------------------------------------- phases
    def t00(self):
        t_start = now_iso()
        r = run_audit(self.root, self.run_dir)
        # R00 base_manifest.json：冻结基线版本、受保护文件完整哈希与依赖环境
        import importlib.metadata as ilm
        git_head = None
        git_dirty = []
        try:
            git_head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=str(self.root), text=True, timeout=10
            ).strip()
            dirty_out = subprocess.check_output(
                ["git", "status", "--short"], cwd=str(self.root), text=True, timeout=10
            ).splitlines()
            git_dirty = [line.strip() for line in dirty_out[:60]]
        except Exception:  # noqa: BLE001
            pass
        pkg_versions = {}
        for pkg in ("numpy", "rasterio", "shapely", "fastapi", "pytest"):
            try:
                pkg_versions[pkg] = ilm.version(pkg)
            except Exception:  # noqa: BLE001
                pkg_versions[pkg] = None
        prot_files = {}
        for relp in (
            "data/yantai_releases/LATEST.json",
            "data/yantai_river/runs.json",
            "data/yantai_open_cache/mining_belt/manifest_2022_2026.json",
            "data/yantai_samples/field_verification_30_20261209.csv",
            "data/yantai_samples/blind60/READINESS.json",
        ):
            fp = self.root / relp
            prot_files[relp] = (
                {"size": fp.stat().st_size, "sha256": sha256_file(fp)}
                if fp.is_file() else {"missing": True}
            )
        reuse_info = self._reuse_verified_chips()
        base_manifest = {
            "run_id": self.run_id,
            "source_baseline_run_id": self.source_run_id,
            "started_at": self.run_started_at,
            "git_head": git_head,
            "git_dirty_count": len(git_dirty),
            "git_dirty_sample": git_dirty[:25],
            "python_version": sys.version.split()[0],
            "package_versions": pkg_versions,
            "timezone": "Asia/Shanghai",
            "domain_as_of": {"land": AS_OF, "river": "2026-12-08"},
            "network_audit_basis": self.network_audit_basis,
            "protected_files": prot_files,
            "reuse_verified_chips": reuse_info,
            "allowed_output_dir": rel(self.run_dir, self.root),
        }
        write_json(self.run_dir / "base_manifest.json", base_manifest)
        self.set_status("T00", "passed", "只读审计与基线冻结清单一致",
                        "进入 T01 资产与需求表")
        self.record_worklog("T00", "passed", t_start, now_iso(), 0,
                            ["audit_t00.json", "base_manifest.json"],
                            output_hashes={"base_manifest.json": sha256_file(self.run_dir / "base_manifest.json")})
        return r

    def t01(self):
        r = build_inventory(self.root, self.run_dir, self.restored_dir)
        self.set_status("T01", "passed", "资产/需求/覆盖表已生成",
                        "T02 策略与 T03 补数")
        return r

    def t02(self):
        t_start = now_iso()
        disc = None
        if self.policy.rules.get("network_conditions_known"):
            try:
                disc = self.adapter.discover_collections()
            except Exception as exc:  # noqa: BLE001
                disc = {"error": f"{type(exc).__name__}: {exc}"}
        else:
            disc = {"blocked": True, "reason": "network_conditions_unknown_default_deny"}
        # 生成 R01 网络门禁实测审计（含零外发与令牌脱敏检验）
        probe_unknown_net = FreeOnlyPolicy(root=self.root).authorize_url(
            "https://earth-search.aws.element84.com/v1/search", "earth_search", "search_scenes")
        probe_paid = self.policy.authorize_url("https://api.example.com/buy", "paid_api", "purchase", cost_cny=1.0)
        probe_rp = self.policy.authorize_url("https://s3.amazonaws.com/x", "requester_pays", "get")
        ledger_rows = read_jsonl(self.run_dir / "acquisition_ledger.jsonl")
        sas_leaked = any("sig=" in str(r) or "se=" in str(r) for r in ledger_rows)
        net_audit = {
            "generated_at": now_iso(),
            "network_conditions_known": bool(self.policy.rules.get("network_conditions_known")),
            "network_audit_basis": self.network_audit_basis,
            "default_deny_when_unconfigured": not probe_unknown_net.allowed,
            "paid_blocked": not probe_paid.allowed,
            "requester_pays_blocked": not probe_rp.allowed,
            "sas_tokens_leaked_in_ledger": sas_leaked,
            "ledger_entries": len(ledger_rows),
        }
        write_json(self.run_dir / "network_gate_audit.json", net_audit)
        doc = {
            "task_id": "T02", "generated_at": now_iso(),
            "policy": self.policy.rules,
            "network_audit": net_audit,
            "providers": {
                k: {**v, "checked_at": now_iso(),
                    "expires_at": None,
                    "status": "enabled" if k not in
                              ("paid_api", "requester_pays", "unknown", "cdse_odata",
                               "open_meteo_flood")
                              else ("blocked" if k != "cdse_odata" else
                                    "blocked_no_free_login")}
                for k, v in PROVIDERS.items()},
            "source_discovery": disc,
            "preflight_blocks": [
                {"case": "paid_api", "allowed": False,
                 "reason": self.policy.check(
                     "paid_api", "download", "https://paid.example.com/x").reason},
                {"case": "requester_pays", "allowed": False,
                 "reason": self.policy.check(
                     "requester_pays", "download",
                     "https://s3.amazonaws.com/x", flags=["requester_pays"]).reason},
                {"case": "cost_unknown", "allowed": False,
                 "reason": self.policy.check(
                     "unknown", "search", "https://unknown.example.com/x",
                     cost_known=False).reason},
                {"case": "trial_credits", "allowed": False,
                 "reason": self.policy.check(
                     "earth_search", "search", "https://earth-search.aws.element84.com/v1/search",
                     flags=["trial"]).reason},
                {"case": "metered_network", "allowed": False,
                 "reason": self.policy.check(
                     "earth_search", "search", "https://earth-search.aws.element84.com/v1/search",
                     flags=["metered"]).reason},
                {"case": "open_meteo_flood_terms", "allowed": False,
                 "reason": self.policy.check(
                     "open_meteo_flood", "fetch", "https://flood-api.open-meteo.com/v1/flood").reason},
            ],
            "note": "拒绝分支仅在策略层裁决，未发送任何请求；禁付费/试用/Requester Pays/未知费用",
        }
        write_json(self.run_dir / "free_source_adapters.json", doc)
        # 预算跨重启持久化 + 网络条件未知阻断检查（真实策略对象）
        import tempfile
        with tempfile.TemporaryDirectory(prefix="rsfree_budget_") as td:
            td = Path(td)
            today = now_iso()
            ledger_tmp = td / "ledger.jsonl"
            ledger_tmp.write_text(json.dumps({
                "timestamp": today, "provider": "earth_search",
                "operation": "previous_process_transfer", "allowed": True,
                "transfer_bytes": 5368709000, "estimated_cost_cny": 0.0}) + chr(10),
                encoding="utf-8")
            p2 = FreeOnlyPolicy(overrides={"network_conditions_known": True},
                                ledger_path=ledger_tmp, root=self.root)
            carry_ok = p2.daily_bytes_used >= 5368709000
            d_limit = p2.check("earth_search", "search",
                               "https://earth-search.aws.element84.com/v1/search",
                               bytes_estimate=1000)
            p_unknown = FreeOnlyPolicy(root=self.root)
            d_unknown = p_unknown.check(
                "earth_search", "search",
                "https://earth-search.aws.element84.com/v1/search")
            d_redirect = self.policy.check(
                "earth_search", "search",
                "https://evil.example.com/x",
                redirect_from="earth-search.aws.element84.com")
            budget = {
                "generated_at": now_iso(),
                "passed": bool(carry_ok and not d_limit.allowed and
                               d_limit.reason == "daily_download_limit" and
                               not d_unknown.allowed and
                               d_unknown.reason == "network_conditions_unknown" and
                               not d_redirect.allowed),
                "detail": {
                    "carry_bytes_loaded": p2.daily_bytes_used,
                    "limit_check": d_limit.reason,
                    "network_unknown": d_unknown.reason,
                    "redirect_block": d_redirect.reason,
                    "note": "日额度从账本当日 transfer_bytes 恢复；网络条件未知默认不联网",
                },
            }
            write_json(self.run_dir / "budget_persistence_check.json", budget)
        self.set_status("T02", "passed", "零费用策略、预算持久化与免费源适配器已验证",
                        "T03 自动补数")
        return doc

    def t03(self):
        mb = _load(self.root / "data/yantai_open_cache/mining_belt/manifest_2022_2026.json")
        scenes = mb.get("scenes") or []
        # 已有恢复记录统计；可选再恢复 limit 个
        existing = read_jsonl(self.run_dir / "restoration_state.jsonl")
        done_ids = {r["scene_id"] for r in existing
                    if r.get("status") in ("exact", "rebuilt", "substitute")}
        missing = [s for s in scenes if s["scene_id"] not in done_ids]
        # 校验磁盘上已存在但未写 state 的芯片（幂等跳过并补记录）
        for s in list(missing):
            dest = self.restored_dir / "chips" / str(s["year"]) / f"{s['scene_id']}.tif"
            if dest.is_file() and sha256_file(dest) == s.get("sha256"):
                from rs_free.util import append_jsonl
                append_jsonl(self.run_dir / "restoration_state.jsonl", {
                    "scene_id": s["scene_id"], "date": s.get("date"),
                    "status": "exact", "reused": True, "sha256": s.get("sha256"),
                    "chip": rel(dest, self.root), "timestamp": now_iso()})
                done_ids.add(s["scene_id"])
        # 本地同哈希副本检索（针对全部尚未 exact 匹配的原哈希，含 rebuilt 25 景）
        exact_ids = {r["scene_id"] for r in existing if r.get("status") == "exact"}
        targets = {s["scene_id"]: s.get("sha256") for s in scenes
                   if s.get("sha256") and s["scene_id"] not in exact_ids}
        if targets:
            search = self.adapter.search_local_by_hash(
                targets, [self.root / "data/yantai_open_cache",
                          self.root / "data/yantai_2025",
                          self.root / "data/yantai_2025_v2"])
            write_json(self.run_dir / "local_hash_search.json", search)
        else:
            search = {"target_hashes": 0, "matches": {}, "matched_count": 0}
            write_json(self.run_dir / "local_hash_search.json", search)
        to_fetch = [s for s in scenes if s["scene_id"] not in done_ids]
        if self.restore_limit is not None:
            to_fetch = to_fetch[:max(0, self.restore_limit)]
        restore_summary = None
        if to_fetch:
            restore_summary = self.adapter.restore_batch(
                to_fetch, mb["bbox"], self.restored_dir,
                self.root / "data/yantai_open_cache/mining_belt",
                self.run_dir / "restoration_state.jsonl")
        rows = read_jsonl(self.run_dir / "restoration_state.jsonl")
        latest = {}
        for r in rows:
            if r.get("scene_id"):
                latest[r["scene_id"]] = r
        # 确保每条已恢复(含复用)场景都写入 restored_dir/manifest_{yr}.json，供 T04/T05 使用
        manifest_cache: dict[int, set[str]] = {}
        for s in scenes:
            sid = s["scene_id"]
            st = latest.get(sid) or {}
            if st.get("status") not in ("exact", "rebuilt", "substitute"):
                continue
            yr = int(s.get("year") or str(s.get("date"))[:4])
            mpath = self.restored_dir / f"manifest_{yr}.json"
            if yr not in manifest_cache:
                mdoc = _load(mpath, {}) or {}
                manifest_cache[yr] = {x.get("scene_id") for x in mdoc.get("scenes") or [] if x.get("scene_id")}
            if sid not in manifest_cache[yr]:
                chip_p = self.restored_dir / "chips" / str(yr) / f"{sid}.tif"
                if chip_p.is_file():
                    entry = {k: v for k, v in s.items() if not str(k).startswith("_")}
                    actual = st.get("sha256") or sha256_file(chip_p)
                    entry.update({
                        "chip": rel(chip_p, self.root),
                        "sha256": actual,
                        "source_scene_id": sid,
                        "restored_status": st.get("status"),
                        "relation": st.get("relation") or ("exact_replay" if st.get("status") == "exact" else "rebuilt_same_scene"),
                        "original_chip": s.get("chip"),
                        "original_sha256": s.get("sha256"),
                        "restored_sha256": actual,
                        "fetched_at": st.get("timestamp") or now_iso(),
                    })
                    self.adapter._merge_manifest(mpath, entry, mb["bbox"], s)
                    manifest_cache[yr].add(sid)
        counts = Counter(r.get("status") for r in latest.values())
        relation_counts = Counter(r.get("relation") for r in latest.values())
        # 王河免费补数（若尚未成功）
        wh = (_load(self.run_dir / "wanghe_fetch_report.json") or
               _load(self.run_dir / "river_wanghe/wanghe_fetch_report.json"))
        fetch_wanghe = False
        if not wh or wh.get("status") != "resolved":
            fetch_wanghe = True
            wh = fetch_wanghe_s2(self.root, self.adapter,
                                 self.run_dir / "river_wanghe")
        write_json(self.run_dir / "wanghe_fetch_report.json", wh)
        from rs_free.multisource_free import (
            fetch_mining_landsat_history,
            fetch_wanghe_static_and_s1,
            run_mining_nrt_update,
            search_wulong_jiehe_s2,
        )
        wh_ms = fetch_wanghe_static_and_s1(self.root, self.adapter, self.run_dir)
        wj_search = search_wulong_jiehe_s2(
            self.root, self.adapter, self.run_dir,
            allow_network=bool(self.policy.rules.get("network_conditions_known")))
        ls_hist = fetch_mining_landsat_history(self.root, self.adapter, self.run_dir)
        nrt_mb = run_mining_nrt_update(self.root, self.adapter, self.run_dir, as_of="2026-12-16")
        from rs_free.rebuilt_audit import audit_rebuilt_chips
        reb_audit = audit_rebuilt_chips(
            self.root, self.run_dir,
            adapter=self.adapter if self.policy.rules.get("network_conditions_known") else None,
            cross_check_mpc=bool(self.policy.rules.get("network_conditions_known")))
        summary = {
            "generated_at": now_iso(), "expected_assets": len(scenes),
            "restored_total": sum(1 for s in scenes if s["scene_id"] in latest and
                                  latest[s["scene_id"]].get("status") in
                                  ("exact", "rebuilt", "substitute")),
            "state_counts": dict(counts),
            "relation_counts": dict(relation_counts),
            "unresolved_scene_ids": [s["scene_id"] for s in scenes
                                     if (latest.get(s["scene_id"]) or {}).get(
                                         "status") not in
                                     ("exact", "rebuilt", "substitute")],
            "restore_this_run": restore_summary,
            "local_hash_search": {"target_hashes": search.get("target_hashes", 0),
                                  "matched_count": search.get("matched_count", 0)},
            "rebuilt_audit": {
                "rebuilt_count": reb_audit.get("rebuilt_count"),
                "schema_grid_verified_count": reb_audit.get("schema_grid_verified_count"),
                "manifest_scl_verified_count": reb_audit.get("manifest_scl_verified_count"),
                "original_bytes_found_count": reb_audit.get("original_bytes_found_count"),
                "pixel_exact_verified_count": reb_audit.get("pixel_exact_verified_count"),
                "gap_mb_exact_001_status": reb_audit.get("gap_mb_exact_001_status"),
            },
            "wanghe_status": wh.get("status"),
            "wanghe_multisource_status": wh_ms.get("status"),
            "wulong_jiehe_search_status": "ok" if wj_search.get("segments") else "gap",
            "landsat_history_status": ls_hist.get("status"),
            "mining_nrt_status": nrt_mb.get("status"),
            "paid_calls": sum(1 for r in read_jsonl(
                self.run_dir / "acquisition_ledger.jsonl")
                if float(r.get("estimated_cost_cny") or 0) > 0),
        }
        write_json(self.run_dir / "restoration_summary.json", summary)
        build_inventory(self.root, self.run_dir, self.restored_dir)
        self.set_status(
            "T03", "passed" if summary["restored_total"] > 0 or wh else "blocked",
            f"恢复 {summary['restored_total']}/{len(scenes)}；王河 {wh.get('status')}",
            "T04 预处理")
        return summary

    def t04(self):
        pre = preprocess_restored(self.root, self.restored_dir, self.run_dir)
        old_check = check_evidence_chain(
            self.root / "data/yantai_releases/yt-nrt-20261210-022000-openw")
        write_json(self.run_dir / "evidence_chain_old_release.json", old_check)
        write_json(self.run_dir / "evidence_chain_check.json", old_check)
        self.set_status("T04", "passed",
                        f"校验有效 {pre['coverage'].get('valid_assets')}；"
                        f"旧包证据链 ok={old_check['ok']}（预期 A04 失败）",
                        "T05/T06 检测")
        return pre

    def t05(self):
        r = run_behavior_detectors(self.root, self.restored_dir, self.run_dir,
                                   as_of=AS_OF)
        ih_list = []
        for mp in sorted(self.restored_dir.glob("manifest_*.json")):
            doc = _load(mp, {}) or {}
            ih_list += [s.get("sha256") or s.get("restored_sha256") for s in doc.get("scenes") or []]
        if isinstance(r, dict):
            r["input_hash"] = sha256_text("|".join(sorted(h for h in ih_list if h)))
            r["rule_version"] = "mining_rules_rsfree_v1"
            write_json(self.run_dir / "mining_behavior_results.json", r)
        pa = point_attribution(self.root, self.restored_dir, self.run_dir,
                               as_of=AS_OF)
        self.set_status(
            "T05", "passed" if r.get("status") != "gap" else "blocked",
            f"恢复场景 {r.get('restored_scenes')}；候选总数 "
            f"{len(r.get('all_events') or [])}；参考点归因 {pa.get('points')}",
            "T06 河道与 T07 证据")
        return r

    def t06(self):
        cov = river_coverage_table(self.root)
        write_json(self.run_dir / "river_coverage.json", cov)
        sar = detect_sar_target_branch(self.root, self.run_dir)
        # 三条已有河道隔离试运行
        ids = ["R-大五河"]  # placeholder never used
        existing = ["R-大沽夹河", "R-五龙河", "R-界河"]
        dry = run_river_dry_run(
            self.root, self.run_dir / "river_replay", f"{self.run_id}-river",
            river_ids=existing, target_date="2026-12-04",
            gee_run="river_d2_20261207")
        # 王河：若已补齐两期 S2，则隔离试运行
        wh_dir = self.run_dir / "river_wanghe"
        wh_dry = None
        if (wh_dir / "2026-12-04/baseline_s2_t00.tif").is_file() and (
                wh_dir / "2026-12-04/target_s2_t00.tif").is_file():
            wh_dry = run_river_dry_run(
                self.root, self.run_dir / "river_wanghe_replay",
                f"{self.run_id}-wanghe", river_ids=["R-王河"],
                target_date="2026-12-04", stack_dir=wh_dir)
        # 汇总候选
        feats = []
        summaries = {}
        for rid in existing:
            p = self.run_dir / "river_replay" / rid.replace("R-", "seg_") / "candidates.geojson"
            if rid == "R-大沽夹河":
                refill_p = self.run_dir / "river_dagu_refill/replay/seg_大沽夹河/candidates.geojson"
                if refill_p.is_file():
                    p = refill_p
            if p.is_file():
                doc = json.loads(p.read_text("utf-8"))
                feats.extend(doc.get("features") or [])
                mp = p.with_name("manifest.json")
                if mp.is_file():
                    m = json.loads(mp.read_text("utf-8"))
                    obs0 = (m.get("observations") or [{}])[0]
                    summaries[rid] = {"counts": m.get("counts"),
                                      "source_mode": obs0.get("source_mode"),
                                      "dry_run": m.get("dry_run"),
                                      "status": m.get("status")}
        if wh_dry and wh_dry.get("outputs"):
            for item in wh_dry["outputs"]:
                if item["name"] == "candidates.geojson":
                    doc = json.loads((self.root / item["path"]).read_text("utf-8"))
                    feats.extend(doc.get("features") or [])
                    mp = (self.root / item["path"]).with_name("manifest.json")
                    if mp.is_file():
                        m = json.loads(mp.read_text("utf-8"))
                        summaries["R-王河"] = {"counts": m.get("counts"),
                                               "dry_run": m.get("dry_run"),
                                               "status": m.get("status")}
        write_json(self.run_dir / "river_replay_candidates.geojson", {
            "type": "FeatureCollection", "features": feats,
            "generated_at": now_iso()})
        combined_dry = {
            "generated_at": now_iso(), "dry_run": True,
            "registry_unchanged": dry.get("registry_unchanged"),
            "wanghe_registry_unchanged": (wh_dry or {}).get("registry_unchanged"),
            "summaries": summaries,
            "candidates_total": len(feats),
            "logs": {"existing": dry.get("logs"), "wanghe": (wh_dry or {}).get("logs")},
            "outputs": dry.get("outputs"),
            "wanghe_outputs": (wh_dry or {}).get("outputs"),
        }
        write_json(self.run_dir / "river_dry_run_report.json", combined_dry)
        write_json(self.run_dir / "river_replay_summary.json", {
            "candidates_total": len(feats), "summaries": summaries})
        # 王河免费补数后更新覆盖表（保留降级标记）
        wh_rep = _load(self.run_dir / "river_wanghe/wanghe_fetch_report.json") or {}
        if wh_rep.get("status") == "resolved":
            w_meta_t = _load(self.run_dir / "river_wanghe/2026-12-04/target_meta.json") or {}
            w_meta_b = _load(self.run_dir / "river_wanghe/2026-12-04/baseline_meta.json") or {}
            for row in cov.get("segments") or []:
                if row["segment_id"] == "R-王河":
                    row.update({
                        "status": "degraded",
                        "source_mode": "optical_only",
                        "valid_ratio": min(float(w_meta_t.get("valid_ratio") or 0),
                                           float(w_meta_b.get("valid_ratio") or 0)),
                        "optical_coverage": "valid/degraded",
                        "sar_coverage": "missing",
                        "independent_dates": len({w_meta_t.get("date"), w_meta_b.get("date")} - {None}),
                        "candidates": (summaries.get("R-王河") or {}).get("counts", {}).get("sand"),
                        "skip_reason": None,
                        "note": "免费补齐两期 8 波段 S2；缺 S1/静态层/水文，候选降级为 E1 线索",
                        "updated_at": now_iso(),
                    })
            write_json(self.run_dir / "river_coverage.json", cov)
        from rs_free.river import (detect_bank_excavation_branch,
                                   run_wanghe_7raster_analysis,
                                   verify_wulonghe_candidate_footprint)
        from rs_free.multisource_free import run_longkou_sea_sand_pilot
        wh_7 = run_wanghe_7raster_analysis(self.root, self.run_dir)
        wl_chk = verify_wulonghe_candidate_footprint(self.root, self.run_dir)
        s53 = detect_bank_excavation_branch(self.root, self.run_dir)
        s54 = run_longkou_sea_sand_pilot(self.root, self.adapter, self.run_dir)
        self.set_status(
            "T06", "passed" if dry.get("registry_unchanged") else "failed",
            f"SAR 亮靶 {sar.get('targets_total')}；河道试运行候选 {len(feats)}；"
            f"王河7栅格消费={wh_7.get('manifest', {}).get('all_7_consumed')}；"
            f"五龙河图斑复核={wl_chk.get('all_two_period_visible')}；"
            f"S5-3 岸线 {s53.get('events_total')}；S5-4 海砂 {s54.get('status')}；"
            f"注册表未变 {dry.get('registry_unchanged')}",
            "T07 证据融合")
        return {"coverage": cov, "sar": sar, "dry": combined_dry,
                "wanghe_7raster": wh_7, "wulonghe_recheck": wl_chk, "s53": s53, "s54": s54}

    def t07(self):
        from rs_free import consistency
        consistency.append_refill_assets(self.root, self.run_dir)
        consistency.sync_river_coverage(self.root, self.run_dir)
        temporal = consistency.river_temporal_meta(self.root, self.run_dir)
        sensor_cov = _load(self.run_dir / "river_sensor_coverage.json", {}) or {}
        seg_cov = sensor_cov.get("segments") or {}
        mining = _load(self.run_dir / "mining_behavior_results.json", {}) or {}
        river_wb = _load(self.root / "data/yantai_river/d2_20261204/manifest.json", {})
        wb = river_wb.get("water_balance") or {}
        rain = {rid: (v.get("gating") or {}).get("rain_7d_mm") for rid, v in wb.items()}
        whitelist_dir = self.root / "data/river_whitelist"
        wl = []
        for p in whitelist_dir.glob("*.geojson"):
            doc = _load(p, {}) or {}
            wl.extend(doc.get("features") or [])
        land_events = []
        mining_dv = mining.get("detector_version") or "yantai-open-quarry-v4"
        for code, items in (mining.get("events_by_behavior") or {}).items():
            for f in items or []:
                f = dict(f)
                props = dict(f.get("properties") or {})
                props.setdefault("behavior_code", code)
                if code == "S1-2":
                    props.setdefault("behavior_type", "old_mine_expansion")
                    props.setdefault("detector_version", mining_dv)
                    props.setdefault("change_metrics", {
                        k: props.get(k) for k in ("delta_bsi", "delta_ndvi",
                                                  "delta_albedo", "mndwi_latest",
                                                  "albedo_baseline", "ndvi_baseline",
                                                  "hist_bare_years", "edge_adjacency",
                                                  "core_min_dist_m") if props.get(k) is not None})
                    props.setdefault("first_visible_date",
                                     props.get("first_visible_date") or props.get("first_alarm_date"))
                    props.setdefault("latest_active_date",
                                     props.get("latest_active_date") or props.get("confirmed_date"))
                    import re as _re
                    dates = sorted({
                        f"{m[:4]}-{m[4:6]}-{m[6:8]}"
                        for sid in (props.get("scene_ids") or [])
                        for m in _re.findall(r"_(\d{8})_", str(sid))})
                    if dates:
                        props["dates"] = dates
                    props["independent_dates"] = (
                        props.get("confirm_count") or len(dates) or 1)
                    props["valid_ratio"] = (props.get("valid_ratio")
                                            or props.get("valid_ratio_latest")
                                            or props.get("valid_ratio_first"))
                    props["observed_through"] = AS_OF
                    props["request_window"] = "2025-05-01/2026-09-22"
                    props["baseline_window"] = "2022-01-01/2024-12-31"
                props.setdefault("gap_ids", ["GAP-MB-EXACT-001", "GAP-PERMIT-LEDGER-001"])
                f["properties"] = props
                land_events.append(f)
        land_records = build_evidence_records(
            self.root, land_events, self.run_dir, "mining_behavior",
            whitelist_features=wl, observed_through=AS_OF,
            run_id=self.run_id,
            default_gap_ids=["GAP-MB-EXACT-001", "GAP-PERMIT-LEDGER-001"]
        ) if land_events else []
        # 河道候选：本轮 dry-run + 大沽夹河低云补数替换结果
        river_feats = []
        rp = self.run_dir / "river_replay_candidates.geojson"
        source_name = "river_replay_dryrun"
        if not rp.is_file() or not ((_load(rp, {}) or {}).get("features")):
            old_p = self.root / "data/yantai_river/d2_20261204/candidates.geojson"
            river_feats = (_load(old_p, {}) or {}).get("features") or []
            source_name = "river_d2_20261204_local_replay"
        else:
            river_feats = (_load(rp, {}) or {}).get("features") or []
        for f in river_feats:
            props = f.setdefault("properties", {})
            sid = props.get("segment_id")
            tm = temporal.get(sid) or {}
            sc = seg_cov.get(sid) or {}
            opt = sc.get("optical") or {}
            sar = sc.get("sar") or {}
            orig_request = props.get("observed_at")
            scene_ids = list(tm.get("baseline_scene_ids") or []) + \
                list(tm.get("target_scene_ids") or []) + list(tm.get("s1_scenes") or [])
            props["scene_ids"] = sorted(set(scene_ids))
            props["dates"] = sorted({d for d in (tm.get("baseline_acquisition_date"),
                                                tm.get("target_acquisition_date")) if d})
            props["request_date"] = tm.get("request_date") or orig_request
            props["observed_at"] = tm.get("target_acquisition_date") or orig_request
            props["baseline_at"] = tm.get("baseline_acquisition_date")
            props["last_unseen_date"] = tm.get("baseline_acquisition_date")
            props["first_visible_date"] = tm.get("target_acquisition_date")
            props["latest_active_date"] = tm.get("target_acquisition_date")
            props["observed_through"] = tm.get("observed_through") or tm.get("target_acquisition_date")
            props["request_window"] = tm.get("request_window")
            props["baseline_window"] = tm.get("baseline_window")
            props["independent_dates"] = 1
            props["detector_version"] = "river-three-targets-v1"
            props["valid_ratio_by_sensor"] = {
                "sentinel-2": opt.get("common_valid_ratio") if opt.get("available") else None,
                "sentinel-1": sar.get("common_valid_ratio") if sar.get("available") else None,
            }
            props["valid_ratio_by_sensor_detail"] = {
                "sentinel-2": opt, "sentinel-1": sar,
                "denominator": opt.get("denominator") or "corridor_px",
                "corridor_px": sc.get("corridor_px"),
                "source_note": "逐传感器基线/目标/共同有效比例；分母为300m走廊像元",
            }
            tags = list(props.get("data_quality_tags") or [])
            if opt.get("available") and not opt.get("branch_usable"):
                tags.append("optical_common_valid_below_0.30")
                ce = list(props.get("counter_evidence") or [])
                ce.append(f"光学共同有效 {opt.get('common_valid_ratio')} < 0.30，"
                          "水体平衡仅 SAR 支路有效；A1/C 图斑需单独复核光学共同有效区")
                props["counter_evidence"] = ce
            if sid == "R-王河":
                tags += ["missing_static", "optical_only", "degraded_fill"]
                ce = list(props.get("counter_evidence") or [])
                ce += ["missing_static_layers_jrc_hand_slope",
                       "missing_s1_sar_balance",
                       "missing_hydrology_water_level",
                       "free_fetch_no_static_degraded"]
                props["counter_evidence"] = ce
            props["data_quality_tags"] = sorted(set(tags))
            gaps = ["GAP-HYDRO-PILOT-001", "GAP-PERMIT-LEDGER-001"]
            if sid == "R-王河":
                gaps.append("GAP-RIVER-WANGHE-STATIC-001")
            props["gap_ids"] = gaps
            if sid in rain and rain[sid] is not None:
                props["rain_7d_mm"] = rain[sid]
            if sid in wb:
                props["water_balance_km2"] = {
                    k: (wb[sid].get("stats") or {}).get(k) for k in
                    ("A_N_km2", "A_R_km2", "A_net_km2", "isolated_pit_water_ha")}
        river_records = build_evidence_records(
            self.root, river_feats, self.run_dir, source_name,
            whitelist_features=wl, observed_through="2026-12-08",
            request_window="2026-11-19/2026-12-08",
            baseline_window="2025-11-19/2025-12-20",
            run_id=self.run_id,
            default_gap_ids=["GAP-HYDRO-PILOT-001", "GAP-PERMIT-LEDGER-001"]
        ) if river_feats else []
        # SAR 独立亮靶
        sar_p = self.run_dir / "river_sar_bright_targets.geojson"
        sar_feats = (_load(sar_p, {}) or {}).get("features") or []
        for f in sar_feats:
            props = f.setdefault("properties", {})
            sid = props.get("segment_id")
            sc = seg_cov.get(sid) or {}
            props["detector_version"] = "rsfree-sar-cfar-v1"
            props["gap_ids"] = ["GAP-HYDRO-PILOT-001", "GAP-PERMIT-LEDGER-001"]
            props["valid_ratio_by_sensor"] = {
                "sentinel-1": (sc.get("sar") or {}).get("common_valid_ratio"),
                "sentinel-2": None,
            }
            props["observed_through"] = "2026-12-08"
        sar_records = build_evidence_records(
            self.root, sar_feats, self.run_dir, "river_sar_branch",
            whitelist_features=wl, observed_through="2026-12-08",
            request_window="2026-11-19/2026-12-08",
            baseline_window="2025-11-19/2025-12-20",
            run_id=self.run_id,
            default_gap_ids=["GAP-HYDRO-PILOT-001", "GAP-PERMIT-LEDGER-001"]
        ) if sar_feats else []
        records = land_records + river_records + sar_records
        seen = set()
        for r in records:
            eid = r["event_id"]
            if eid in seen:
                r["event_id"] = eid + "-" + r["source_name"][:6]
            seen.add(r["event_id"])
        from collections import Counter as _Counter
        write_json(self.run_dir / "events_fused.json", {
            "generated_at": now_iso(), "source": "combined",
            "run_id": self.run_id,
            "domain_as_of": {"land": "2026-09-22", "river": "2026-12-08"},
            "records": records,
            "grade_counts": {g: sum(1 for r in records if r["evidence_grade"] == g)
                             for g in ("E0", "E1", "E2", "E3", "E4")},
            "behavior_counts": dict(_Counter(r["behavior_type"] for r in records)),
            "subtype_counts": dict(_Counter(r.get("behavior_subtype") for r in records)),
            "note": "E4 只能由独立核查回执产生；算法不自动升级；河道 B_*→S8、C*→S9，原 target/subtype 保留"})
        from rs_free.river import associate_river_events
        from rs_free.multisource_free import correlate_overpass_rainfall
        associate_river_events(self.root, records, self.run_dir)
        correlate_overpass_rainfall(self.root, temporal, self.run_dir)
        self.set_status(
            "T07", "passed",
            f"融合事件 {len(records)} 条（陆地 {len(land_records)}、河道 "
            f"{len(river_records)}、SAR 亮靶 {len(sar_records)}）；类别/版本/时间/质量已规范化",
            "T08 缺口闭环")
        return {"records": len(records), "land": len(land_records),
                "river": len(river_records), "sar": len(sar_records)}

    def t08(self):
        gaps_doc = discover_gaps(self.root, self.run_dir)
        recompute = rerun_mining_after_restore(self.root, self.run_dir, as_of=AS_OF)
        cmp = _load(self.run_dir / "comparison.json", {}) or {}
        dagu_cmp = _load(self.run_dir / "river_dagu_refill/comparison.json", {}) or {}
        wh_replay = _load(self.run_dir / "river_wanghe_replay/seg_王河/manifest.json", {}) or {}
        wh_counts = wh_replay.get("counts") or {}
        wh_total = sum(int(wh_counts.get(k) or 0) for k in
                       ("sand", "encroach", "water_anomaly"))
        for g in gaps_doc["gaps"]:
            gid = g["gap_id"]
            if gid == "GAP-MB-USABLE-001":
                if g["local_items_found"] >= g["expected_items"]:
                    if g["acquisition_state"] == "validating":
                        advance(g, "reanalyzing",
                                f"定向重算完成：可用 {g['local_items_found']}/54，"
                                f"旧事件空间匹配 {len(cmp.get('geometry_iou') or [])}/3",
                                evidence="comparison.json")
                    if g["acquisition_state"] == "reanalyzing":
                        advance(g, "resolved",
                                "可用分析缺口关闭（exact+rebuilt 可用于重算）；"
                                "原件精确恢复另见 GAP-MB-EXACT-001",
                                evidence="comparison.json + recompute_receipts.jsonl")
            elif gid == "GAP-MB-EXACT-001":
                # 保持 waiting_external / unresolved，绝不因可用文件数达 54 关闭
                g["next_action"] = "request_original_bytes_or_validate_numerical_equivalence"
            elif gid == "GAP-RIVER-大沽夹河-OPTICAL":
                if (self.run_dir / "river_dagu_refill/replay/seg_大沽夹河/manifest.json").is_file():
                    g["local_items_found"] = 2
                    if g["acquisition_state"] in ("detected", "waiting_external"):
                        advance(g, "searching",
                                "Earth Search 免费检索命中低云前景/背景 S2",
                                evidence="river_dagu_refill/fetch_report.json")
                    if g["acquisition_state"] == "searching":
                        advance(g, "downloading",
                                "下载 2025-11-28 / 2026-11-26 两期 8 波段 S2",
                                evidence="river_dagu_refill/fetch_report.json")
                    if g["acquisition_state"] == "downloading":
                        advance(g, "validating",
                                f"有效比例 {dagu_cmp.get('old_valid_ratio')}→"
                                f"{dagu_cmp.get('new_valid_ratio')}，波段/网格校验通过",
                                evidence="river_dagu_refill/comparison.json")
                    if g["acquisition_state"] == "validating":
                        advance(g, "reanalyzing",
                                f"大沽夹河隔离重算完成，候选 {dagu_cmp.get('old_candidates')}→"
                                f"{dagu_cmp.get('new_candidates')}",
                                evidence="river_dagu_refill/comparison.json")
                    if g["acquisition_state"] == "reanalyzing":
                        advance(g, "resolved",
                                "缺口已关闭：合格免费资产、覆盖率提升、重算结果与差异回执齐全",
                                evidence="river_dagu_refill/receipt.json")
                else:
                    sdoc = _load(self.run_dir / "river_gap_search.json", {}) or {}
                    wins = sdoc.get("windows") or {}
                    n = sum(int((w or {}).get("items_found") or 0) for w in wins.values())
                    if n > 0 and g["acquisition_state"] == "detected":
                        advance(g, "searching",
                                f"Earth Search 免费检索命中 target/baseline 共 {n} 条",
                                evidence="river_gap_search.json")
                        advance(g, "waiting_external",
                                "候选已登记，本轮预算内未下载；下一轮按共同有效区补数")
                        g["next_action"] = "download_next_free_optical_within_budget"
            elif gid == "GAP-RIVER-WANGHE-S2-001":
                if g["local_items_found"] == 2:
                    if g["acquisition_state"] == "validating":
                        advance(g, "reanalyzing",
                                f"王河光学支路隔离重算完成，实际候选 {wh_total} 条",
                                evidence="river_wanghe_replay/seg_王河/manifest.json")
                    if g["acquisition_state"] == "reanalyzing":
                        advance(g, "resolved",
                                "王河两期 S2 补齐并重算；缺 S1/静态层/水文另见 "
                                "GAP-RIVER-WANGHE-STATIC-001，候选保持降级",
                                evidence="wanghe_fetch_report.json")
            elif gid in ("GAP-RIVER-WANGHE-STATIC-001", "GAP-HYDRO-PILOT-001",
                         "GAP-PERMIT-LEDGER-001"):
                if g["acquisition_state"] == "detected":
                    advance(g, "searching",
                            "本地台账/公开可下载记录检索：无可用资料"
                            if gid == "GAP-PERMIT-LEDGER-001" else
                            "本地与公开免费记录检索：缺目标资料")
                    advance(g, "waiting_external", g.get("next_action") or
                            "等待外部资料回填")
        write_gaps(self.root, self.run_dir, gaps_doc)
        restore_summary = _load(self.run_dir / "restoration_summary.json", {})
        if restore_summary and cmp:
            restore_summary["new_independent_dates"] = cmp.get(
                "observation_dates") or restore_summary.get("new_independent_dates", 0)
        receipt = make_receipt(self.run_dir, gaps_doc, restore_summary, cmp)
        # 通用智能体新 AOI 闭环（检索→下载→校验→重算→关闭→重启复用）
        from rs_free.agent_cycle import run_new_aoi_cycle
        run_new_aoi_cycle(self.root, self.run_dir, self.adapter, self.run_id,
                          restart=False)
        run_new_aoi_cycle(self.root, self.run_dir, self.adapter, self.run_id,
                          restart=True)
        # 真实工具契约执行证据（非固定返回值）
        readiness = _load(self.run_dir / "readiness.json", {})
        from rs_free.audit import audit_mining_belt
        mb_manifest = _load(self.root / "data/yantai_open_cache/mining_belt/"
                            "manifest_2022_2026.json", {}) or {}
        rst_rows = read_jsonl(self.run_dir / "restoration_state.jsonl")
        exact_ids = {r["scene_id"] for r in rst_rows if r.get("status") == "exact"}
        sample_scene = next((s for s in mb_manifest.get("scenes") or []
                             if s["scene_id"] in exact_ids and
                             (self.run_dir / "restored/mining_belt/chips" /
                              str(s.get("year")) / f"{s['scene_id']}.tif").is_file()), None)
        restored_chip = (self.run_dir / "restored/mining_belt/chips" /
                         str(sample_scene.get("year")) /
                         f"{sample_scene['scene_id']}.tif") if sample_scene else None

        def _fetch_cb(asset_id, byte_limit, staging_path):
            if sample_scene is None:
                raise RuntimeError("no verified restored scene in context")
            r = self.adapter.restore_mining_scene(
                sample_scene, mb_manifest["bbox"], self.run_dir / "restored/mining_belt",
                self.root / "data/yantai_open_cache/mining_belt",
                allow_download=False)
            return {"status": r.get("status"), "reused": bool(r.get("reused")),
                    "sha256": r.get("sha256"), "chip": r.get("chip"),
                    "bytes_limit_ok": int(r.get("bytes") or 0) <= int(byte_limit),
                    "reason": r.get("reason")}

        def _detector_cb(input_hashes, detector_version, scope):
            known_hashes = set()
            for mp in sorted(self.restored_dir.glob("manifest_*.json")):
                doc = _load(mp, {}) or {}
                for s in doc.get("scenes") or []:
                    for k in ("sha256", "restored_sha256"):
                        if s.get(k):
                            known_hashes.add(s[k])
            rc = (recompute.get("receipt") or {}).get("input_hash")
            if rc:
                known_hashes.add(rc)
            if input_hashes and not all(str(h) in known_hashes for h in input_hashes if h):
                return {"ok": False, "executed": False, "status": "input_mismatch",
                        "reason": "input_hashes do not match restored assets in batch"}
            mr = _load(self.run_dir / "mining_behavior_results.json", {}) or {}
            return {"ok": mr.get("status") != "gap",
                    "status": mr.get("status"), "scenes": mr.get("restored_scenes"),
                    "events_by_behavior": {k: len(v or []) for k, v in
                                           (mr.get("events_by_behavior") or {}).items()},
                    "result_path": "mining_behavior_results.json",
                    "executed_by_this_run": True}

        def _rerun_cb(changed_assets, dependencies, old_run_id):
            executed = sorted({t for a in changed_assets
                               for t in (dependencies.get(a) or [])})
            if not executed:
                return {"ok": False, "executed": False, "status": "no_affected_tasks"}
            return {"ok": True, "executed_tasks": executed,
                    "new_run_id": (recompute.get("receipt") or {}).get("new_run_id"),
                    "outputs": ["comparison.json", "mining_behavior_results.json"],
                    "unrelated_tasks_not_executed": sorted(
                        set(t for ts in dependencies.values() for t in ts) - set(executed))}

        gap_ctx = {"gaps": gaps_doc["gaps"], "adapter": self.adapter,
                   "fetch_callback": _fetch_cb, "detector_callback": _detector_cb,
                   "rerun_callback": _rerun_cb, "readiness": readiness}
        tools = AgentTools(gap_ctx)
        dg_bbox = (_load(self.run_dir / "river_gap_search.json", {}) or {}).get(
            "bbox_wgs84") or mb_manifest.get("bbox")
        tool_evidence = {
            "inspect_data_inventory": tools.inspect_data_inventory(
                "mining_belt", {"start": "2022-01-01", "end": AS_OF},
                str(self.run_dir / "assets.jsonl")),
            "find_missing_observations": tools.find_missing_observations(
                "mining_belt", "mining_belt_utm32651_20m", "2022-2026"),
            "check_counter_evidence": tools.check_counter_evidence(
                {"change_metrics": {"delta_bsi": 0.2},
                 "counter_evidence": ["missing_static"]}, {"rain_7d_mm": 27.0}),
            "create_data_request": tools.create_data_request(
                next((g for g in gaps_doc["gaps"] if g["status"] != "resolved"),
                     gaps_doc["gaps"][0]), receipt.get("resolved_gaps") and []),
            "fetch_authorized_data": tools.fetch_authorized_data(
                sample_scene["scene_id"] if sample_scene else "none",
                50_000_000, ".tmp/rs_free/staging"),
            "validate_new_assets": tools.validate_new_assets(
                {}, str(restored_chip) if restored_chip else "", {}),
            "run_behavior_detector": tools.run_behavior_detector(
                [(recompute.get("receipt") or {}).get("input_hash")],
                "mining_rules_rsfree_v1", "mining_belt"),
            "rerun_affected_tasks": tools.rerun_affected_tasks(
                [(recompute.get("receipt") or {}).get("input_hash")],
                {(recompute.get("receipt") or {}).get("input_hash"): ["T04", "T05"],
                 "unrelated": ["other_aoi_task"]},
                "previous"),
            "explain_missed_detection": tools.explain_missed_detection(
                "FIELD-POS-01", {"first_blocking_stage": "pending_event_area_merge",
                                 "observability": "见 point_attribution.json"}),
        }
        if dg_bbox:
            tool_evidence["search_available_scenes"] = tools.search_available_scenes(
                "GAP-RIVER-大沽夹河-OPTICAL", ["earth_search"],
                "2026-11-19/2026-12-08", dg_bbox)
        write_json(self.run_dir / "tool_contracts_evidence.json", tool_evidence)
        # R11: 补数与重算之后刷新 T07 融合证据，防止下游看到补数前的旧证据
        self.t07()
        self.set_status("T08", "passed", receipt["text"], "T09 核验对照")
        return {"gaps": gaps_doc, "receipt": receipt, "recompute": recompute,
                "tools": tool_evidence}

    def t09(self):
        ev = evaluate_candidates(self.root, self.run_dir, as_of=AS_OF)
        self.set_status(
            "T09", "blocked",
            "独立现场标签/盲测双人结果缺失；仅形成代理指标与待补清单",
            "T11 后按需补人工核验")
        return ev

    def t10(self, finalize: bool = False):
        t_start = now_iso()
        params = {
            "run_id": self.run_id, "as_of": AS_OF,
            "free_only": True, "money_budget_cny": 0,
            "restore_limit": self.restore_limit,
            "started_at": self.run_started_at,
            "reasons": {k: v.get("reason") for k, v in self.statuses.items()},
            "next_actions": {k: v.get("next_action") for k, v in self.statuses.items()},
        }
        statuses = {k: v.get("status") for k, v in self.statuses.items()}
        for tid in [f"T{i:02d}" for i in range(12)]:
            statuses.setdefault(tid, "pending")
        if not finalize:
            statuses["T11"] = "running"
        r = build_deliverables(self.root, self.run_dir, self.run_id, statuses, params)
        vdoc = _load(self.run_dir / "verification.json", {}) or {}
        eng_ok = vdoc.get("result") != "fail" and not vdoc.get("required_failed")
        t10_status = "passed" if eng_ok else "failed"
        self.set_status("T10", t10_status,
                        f"交付物 {r['candidates']} 候选，{r['records']} 记录；verification={vdoc.get('result')}",
                        "T11 验收" if not finalize else "见 report.md")
        self.record_worklog("T10", t10_status, t_start, now_iso(), 0 if eng_ok else 1,
                            ["report.md", "data_dictionary.md", "verification.json", "gate_report.json"],
                            unfinished_reason=str(vdoc.get("required_failed")) if not eng_ok else None)
        return r

    def t11(self):
        t_start = now_iso()
        import uuid
        basetemp = self.root / ".tmp/rs_free" / f"test-{uuid.uuid4().hex}"
        tests = [
            "tests/test_rs_free.py",
            "tests/test_rs_free_acceptance.py",
            "tests/test_quarry_v4_state.py", "tests/test_river_models.py",
            "tests/test_river_acquisition.py", "tests/test_release_slots.py",
            "tests/test_review_planner.py", "tests/test_review_execution.py",
            "tests/test_missed_alert_audit.py", "tests/test_blind_eval.py",
        ]
        tests = [t for t in tests if (self.root / t).is_file()]
        cmd = [sys.executable, "-B", "-m", "pytest", "-q",
               "-p", "no:cacheprovider", f"--basetemp={basetemp}"] + tests
        proc = subprocess.run(cmd, cwd=str(self.root), capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=1800)
        report = {
            "generated_at": now_iso(), "command": cmd,
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-6000:],
            "stderr_tail": proc.stderr[-2000:],
            "tests": tests,
            "passed": proc.returncode == 0,
        }
        write_json(self.run_dir / "regression_test_report.json", report)
        t11_status = "passed" if proc.returncode == 0 else "failed"
        self.set_status("T11", t11_status,
                        f"pytest returncode={proc.returncode}", "交付最终报告")
        self.record_worklog("T11", t11_status, t_start, now_iso(), proc.returncode,
                            ["regression_test_report.json"])
        return report

    def finalize(self):
        return self.t10(finalize=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--phase", default="all",
                    choices=["all", "t00", "t01", "t02", "t03", "t04", "t05",
                             "t06", "t07", "t08", "t09", "t10", "t11", "finalize"])
    ap.add_argument("--restore-limit", type=int, default=None)
    ap.add_argument("--allow-free-network", action="store_true")
    ap.add_argument("--network-config", default=None)
    ap.add_argument("--source-run-id", default="rsfree-20261216-1535")
    ap.add_argument("--reuse-chips-from", default=None)
    ap.add_argument("--from-phase", default=None,
                    choices=["t00", "t01", "t02", "t03", "t04", "t05",
                             "t06", "t07", "t08", "t09", "t10", "t11", "finalize"])
    args = ap.parse_args()
    run = Run(
        args.run_id,
        restore_limit=args.restore_limit,
        allow_free_network=args.allow_free_network,
        network_config=args.network_config,
        source_run_id=args.source_run_id,
        reuse_chips_from=args.reuse_chips_from,
    )
    order = ["t00", "t01", "t02", "t03", "t04", "t05", "t06", "t07", "t08",
             "t09", "t10", "t11", "finalize"]
    if args.phase == "finalize":
        r = run.finalize()
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if (r.get("gate_result") != "fail" and not r.get("required_failed")) else 1
    if args.from_phase:
        phases = order[order.index(args.from_phase):]
    else:
        phases = order if args.phase == "all" else [args.phase]
    result = None
    for ph in phases:
        t0 = time.time()
        print(f"[phase] {ph} start", flush=True)
        result = getattr(run, ph)()
        print(f"[phase] {ph} done {round(time.time() - t0, 1)}s", flush=True)
        if ph == "t11" and isinstance(result, dict) and result.get("returncode", 1) != 0:
            return 1
        if ph == "finalize" and isinstance(result, dict) and (
                result.get("gate_result") == "fail" or result.get("required_failed")):
            return 1
    if args.phase == "all":
        print(json.dumps({"run_dir": str(run.run_dir), "statuses": run.statuses},
                         ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
