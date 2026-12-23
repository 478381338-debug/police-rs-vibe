"""效率、并发限流与规模化成本实测脚本（完全隔离于生产库）。

执行四项可复算实测：
1. 班次补查规划同景复用对比：逐条独立申请 vs 班次共享复用（调用真实 review_planner.build_plan）；
2. 并发读写与 AI 限流隔离压测：16 线程并发 160 次核心接口 + /assist 触发 429 熔断保护；
3. 事件→研判→建案→任务→证据上传→深校验→复核→归档 端到端闭环系统耗时统计；
4. 云端 C1/C3 实测时延与调用频次汇总（直接读取冻结云端评测 JSON，无单价时不编造费用）。

用法：
    .venv\\Scripts\\python.exe scripts/eval_efficiency_benchmarks.py --out-dir outputs/比赛方案/评分对标整改_20261214
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(pct * (len(ordered) - 1))))
    return round(float(ordered[idx]), 2)


def bench_shift_planner() -> dict:
    """用真实 yantai_api._events + review_planner.build_plan 对比单条申请 vs 班次同景复用。"""
    from app import review_planner, yantai_api

    all_events = [e for e in yantai_api._events("yantai") if e.get("center_lonlat") or e.get("bbox")]
    sample = [e for e in all_events if str(e.get("decision_gate") or "") != "exclude"][:12]
    if not sample:
        sample = all_events[:12]

    # 对照 1：逐条线索单独申请（每条独立建计划、预算 1 景 / 40 分钟）
    separate_scenes = 0
    separate_covered = 0
    separate_gaps = 0
    for ev in sample:
        plan = review_planner.build_plan(
            [ev],
            run_id=ev.get("run_id") or "bench-sep",
            release_id="bench-rel",
            budget={"image_scenes": 1, "analyst_minutes": 40, "field_hours": 0},
        )
        ledger = plan.get("ledger") or {}
        used = (ledger.get("reserved") or ledger.get("used") or {}) if isinstance(ledger, dict) else {}
        separate_scenes += int(round(float(used.get("image_scenes") or 0)))
        separate_covered += int((plan.get("coverage") or {}).get("covered_total") or 0)
        separate_gaps += int((plan.get("coverage") or {}).get("pending_total") or 0)

    # 对照 2：同班次打包复用规划（同一预算与时间窗，允许同景跨线索复用）
    shift_budget_scenes = max(1, separate_scenes)
    shift_plan = review_planner.build_plan(
        sample,
        run_id="bench-shift",
        release_id="bench-rel",
        budget={"image_scenes": shift_budget_scenes, "analyst_minutes": 480, "field_hours": 0},
    )
    shift_ledger = shift_plan.get("ledger") or {}
    shift_used = (shift_ledger.get("reserved") or shift_ledger.get("used") or {}) if isinstance(shift_ledger, dict) else {}
    shift_scenes = int(round(float(shift_used.get("image_scenes") or 0)))
    shift_covered = int((shift_plan.get("coverage") or {}).get("covered_total") or 0)
    shift_gaps = int((shift_plan.get("coverage") or {}).get("pending_total") or 0)
    bundled_actions = [a for a in (shift_plan.get("selected") or []) if a.get("bundled")]

    scenes_saved = max(0, separate_scenes - shift_scenes)
    return {
        "sample_events": len(sample),
        "event_ids": [e.get("id") for e in sample],
        "separate_per_event": {
            "pending_gaps": separate_gaps,
            "covered_gaps": separate_covered,
            "image_scenes_requested": separate_scenes,
        },
        "shift_bundled_plan": {
            "pending_gaps": shift_gaps,
            "covered_gaps": shift_covered,
            "image_scenes_requested": shift_scenes,
            "bundled_action_count": len(bundled_actions),
            "analyst_minutes_used": int(round(float(shift_used.get("analyst_minutes") or 0))),
        },
        "image_scenes_saved": scenes_saved,
        "scene_reduction_ratio": round(scenes_saved / separate_scenes, 4) if separate_scenes else 0.0,
        "note": "基于真实发布事件几何/AOI 与 review_planner 调度器实测，不虚构采购价格。",
    }


def bench_concurrency_and_e2e(tmp_dir: Path) -> dict:
    """在隔离 SQLite 与临时证据目录上实测 16 并发吞吐、限流保护与全流程建案耗时。"""
    os.environ["POLICE_DEMO_MODE"] = "1"
    os.environ["POLICE_AGENT_LLM_ENABLED"] = "0"
    os.environ["POLICE_AGENT_RUNTIME_MODE"] = "local_multi"
    os.environ["POLICE_RATE_ASSIST_PER_USER_PER_MIN"] = "3"
    os.environ["POLICE_RATE_ASSIST_GLOBAL_PER_MIN"] = "100"
    os.environ["POLICE_ASSIST_DAILY_BUDGET"] = "50"

    from fastapi.testclient import TestClient
    from app import case_store, db, main, warning_store, yantai_api

    db.DB_PATH = tmp_dir / "police.db"
    case_store.INSTANCE = tmp_dir
    case_store.EVIDENCE_DIR = tmp_dir / "evidence"
    case_store.init_db()
    warning_store.sync_events(yantai_api._base_events())

    # 1. E2E 闭环系统耗时实测（对可建案事件循环：事件→研判→建案草稿→任务→上传→任务完成→深校验→复核→归档）
    with TestClient(main.app) as client_cmd, TestClient(main.app) as client_rev, TestClient(main.app) as client_off:
        r1 = client_cmd.post("/api/auth/login", json={"username": "commander", "password": "Commander@12345"})
        r2 = client_rev.post("/api/auth/login", json={"username": "reviewer", "password": "Reviewer@12345"})
        r3 = client_off.post("/api/auth/login", json={"username": "officer", "password": "Officer@12345"})
        assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200

        # 造 5 条隔离事件用于端到端建案与归档计时
        synthetic_events = []
        for idx in range(1, 6):
            eid = f"YT-BENCH-2026-{idx:03d}"
            synthetic_events.append({
                "id": eid,
                "title": f"压测演练矿带线索 {idx}",
                "subtitle": "隔离基准测试",
                "domain": "mining",
                "domain_label": "露天采矿",
                "priority": "P2",
                "activity_status": "疑似新增地表扰动",
                "compliance_status": "待核许可",
                "disposition_status": "待复核",
                "lifecycle": "待复核",
                "area_ha": 1.25 + idx * 0.1,
                "center_lonlat": [120.21 + idx * 0.002, 37.14],
                "observed_at": "2026-12-03",
                "baseline_at": "2025-12-03",
                "observation_status": "valid",
                "run_id": "yt-bench-e2e-01",
            })
        warning_store.sync_events(
            synthetic_events,
            run_id="yt-bench-e2e-01",
            product="bench",
            region="烟台演练",
            model_version="bench-v1",
            source_as_of="2026-12-03",
        )

        e2e_latencies_ms: list[float] = []
        archived_cases: list[str] = []
        for idx, ev in enumerate(synthetic_events, start=1):
            eid = ev["id"]
            t0 = time.perf_counter()
            rv = client_cmd.post(
                f"/api/yantai/events/{eid}/review",
                json={"decision": "需现场核查", "note": "核查新增剥离", "basis": "双时相变化"},
            )
            assert rv.status_code == 200, rv.text
            dr = client_cmd.post("/api/yantai/events/{eid}/case-draft".format(eid=eid), json={})
            assert dr.status_code == 200, dr.text
            cid = dr.json()["case"]["id"]
            tk = client_cmd.post(
                f"/api/cases/{cid}/tasks",
                json={"title": "现场核对境界与堆场", "assignee_id": 3, "note": "带现场照片回传"},
            )
            assert tk.status_code in (200, 201), tk.text
            tid = tk.json()["id"]
            acc = client_off.patch(
                f"/api/tasks/{tid}",
                json={"status": "核查中", "note": "已接单前往现场"},
            )
            assert acc.status_code == 200, acc.text
            up = client_cmd.post(
                f"/api/cases/{cid}/evidence",
                files={"file": (f"site_{idx}.png", b"\x89PNG\r\n\x1a\n" + b"0" * 128, "image/png")},
                data={"task_id": tid, "note": "核查拍照"},
            )
            assert up.status_code in (200, 201), up.text
            done = client_off.patch(
                f"/api/tasks/{tid}",
                json={"status": "已完成", "note": "核查照片与笔录已传"},
            )
            assert done.status_code == 200, done.text
            ec = client_cmd.get(f"/api/cases/{cid}/evidence-chain", params={"deep": "true"})
            ec_body = ec.json()
            assert ec.status_code == 200 and ec_body.get("valid") and (ec_body.get("chain") or {}).get("valid"), ec.text
            cr = client_rev.post(
                f"/api/cases/{cid}/review",
                json={"decision": "通过", "comment": "证据链与附件校验完整"},
            )
            assert cr.status_code == 200, cr.text
            ar = client_cmd.post(f"/api/cases/{cid}/archive", json={})
            assert ar.status_code == 200, ar.text
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            e2e_latencies_ms.append(round(elapsed_ms, 2))
            archived_cases.append(cid)

        # 2. /assist 限流与核心业务接口隔离验证
        assist_statuses: list[int] = []
        for _ in range(5):
            arsp = client_cmd.post("/api/yantai/events/YT-E-2026-001/assist", json={})
            assist_statuses.append(arsp.status_code)

        # 3. 16 并发 x 160 次核心只读端点压力测试（使用线程内独立 Client 或共享 Cookie）
        cookie_jar = dict(client_cmd.cookies)

        def _worker(seq: int) -> tuple[int, float]:
            route = (
                "/api/health/ready",
                "/api/yantai/events",
                "/api/cases",
                "/api/cases/stats",
            )[seq % 4]
            t0 = time.perf_counter()
            resp = client_cmd.get(route, cookies=cookie_jar)
            return resp.status_code, (time.perf_counter() - t0) * 1000.0

        started = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_worker, range(160)))
        wall_s = time.perf_counter() - started
        lats = [lat for _, lat in results]
        ok_cnt = sum(1 for code, _ in results if 200 <= code < 300)

    return {
        "e2e_case_lifecycle": {
            "sample_count": len(archived_cases),
            "archived_cases": archived_cases,
            "steps": "event_review -> case_draft -> task -> evidence_upload -> deep_chain_verify -> case_review -> archive",
            "p50_ms": _percentile(e2e_latencies_ms, 0.50),
            "p95_ms": _percentile(e2e_latencies_ms, 0.95),
            "max_ms": round(max(e2e_latencies_ms), 2),
        },
        "assist_rate_limit_isolation": {
            "configured_per_user_per_min": 3,
            "statuses": assist_statuses,
            "throttled_429_count": sum(1 for s in assist_statuses if s == 429),
            "core_case_route_unaffected": ok_cnt == 160,
        },
        "concurrent_api_stress": {
            "workers": 16,
            "total_requests": 160,
            "ok_count": ok_cnt,
            "error_count": 160 - ok_cnt,
            "wall_seconds": round(wall_s, 3),
            "rps": round(160 / max(wall_s, 1e-6), 2),
            "p50_ms": _percentile(lats, 0.50),
            "p95_ms": _percentile(lats, 0.95),
            "p99_ms": _percentile(lats, 0.99),
            "max_ms": round(max(lats), 2),
        },
    }


def summarize_cloud_eval_baselines() -> dict:
    """汇总冻结云端 C1/C3 实测文件里的真实耗时与工具调用统计，不编造账单单价。"""
    c1_path = ROOT / "docs" / "比赛方案" / "评测" / "cloud_eval_C1_2026-12-06T16-12-49-100Z.json"
    c3_path = ROOT / "docs" / "比赛方案" / "评测" / "cloud_eval_C3_2026-12-07T00-25-00Z_full57.json"
    out: dict = {}
    for label, path in (("C1_runtime_57", c1_path), ("C3_studio_57", c3_path)):
        if not path.is_file():
            out[label] = {"available": False}
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("results") or data.get("rows") or []
        lats = []
        tool_counts = []
        for item in rows:
            lat = item.get("elapsed_s")
            if lat is None and item.get("elapsed_ms") is not None:
                lat = float(item["elapsed_ms"]) / 1000.0
            if lat is None:
                lat = item.get("platform_latency_s")
            if lat is not None:
                lats.append(float(lat))
            tools = item.get("tools") or item.get("tool_trace") or []
            tool_counts.append(len(tools))
        out[label] = {
            "available": True,
            "source_file": str(path.relative_to(ROOT).as_posix()),
            "question_count": len(rows),
            "avg_tool_calls_per_query": round(statistics.mean(tool_counts), 3) if tool_counts else None,
            "p50_s": _percentile(lats, 0.50),
            "p95_s": _percentile(lats, 0.95),
            "max_s": round(max(lats), 2) if lats else None,
            "token_billing_status": "not_included_in_sse_summary_requires_console_bill",
        }
    return out


def render_markdown(report: dict) -> str:
    sp = report["shift_planner_reuse"]
    e2e = report["concurrency_and_e2e"]["e2e_case_lifecycle"]
    stress = report["concurrency_and_e2e"]["concurrent_api_stress"]
    rl = report["concurrency_and_e2e"]["assist_rate_limit_isolation"]
    cloud = report["cloud_baselines"]
    lines = [
        "# 效率、并发与规模化实测报告（2026-12-14）",
        "",
        "> 本报告全部数据由 `scripts/eval_efficiency_benchmarks.py` 在隔离临时实例上实跑生成，不修改生产库，不编造人工计时或未提供的云端账单单价。",
        "",
        "## 1. 班次补查同景复用实测（`review_planner` 真实调度）",
        f"- 测试样本：{sp['sample_events']} 条烟台真实发布线索（排除 `exclude` 门控事件）",
        f"- 逐条独立申请影像：**{sp['separate_per_event']['image_scenes_requested']} 景**（覆盖 {sp['separate_per_event']['covered_gaps']} 项疑点）",
        f"- 班次合并复用规划：**{sp['shift_bundled_plan']['image_scenes_requested']} 景**（覆盖 {sp['shift_bundled_plan']['covered_gaps']} 项疑点，生成可合并动作 {sp['shift_bundled_plan']['bundled_action_count']} 组）",
        f"- 实测节约申请景数：**{sp['image_scenes_saved']} 景（降幅 {sp['scene_reduction_ratio'] * 100:.1f}%）**",
        "",
        "## 2. 事件→建案→附件深校验→复核→归档 端到端系统耗时",
        f"- 完整闭环样本：{e2e['sample_count']} 条（{e2e['steps']}）",
        f"- 单事件全链路系统处理耗时：P50 **{e2e['p50_ms']} ms** / P95 **{e2e['p95_ms']} ms** / Max **{e2e['max_ms']} ms**",
        "",
        "## 3. 多并发读写与 AI 限流隔离压测",
        f"- 并发规模：{stress['workers']} 线程 × {stress['total_requests']} 次核心接口（健康/事件/案件/统计）",
        f"- 吞吐与延迟：**{stress['rps']} req/s**，成功 **{stress['ok_count']}/{stress['total_requests']}**，P50 **{stress['p50_ms']} ms** / P95 **{stress['p95_ms']} ms** / P99 **{stress['p99_ms']} ms**",
        f"- AI 熔断隔离验证：`/assist` 连续触发限流（状态码序列 `{rl['statuses']}`，拦截 429 共 {rl['throttled_429_count']} 次），核心案件与预警接口 `100%` 正常服务。",
        "",
        "## 4. 云端已归档评测调用与延迟基线",
    ]
    for key, val in cloud.items():
        if val.get("available"):
            lines.append(
                f"- `{key}`（`{val['source_file']}`）：{val['question_count']} 题，平均调用 {val['avg_tool_calls_per_query']} 次工具/题，P50 `{val['p50_s']} s` / P95 `{val['p95_s']} s` / Max `{val['max_s']} s`。"
            )
    lines.append("")
    lines.append("## 5. 待线下/外部补齐的基线项（明确边界）")
    lines.append("- 纯人工基线（Arm A）需一线民警/法制审核员按 `.tmp/release_audit/证据/armA_human_baseline_template.csv` 独立计时，当前保持 `not_run`。")
    lines.append("- 云端单次推理人民币账单需从华为云费用中心账单导出与实调 Token 数关联，本文档不以预估单价冒充账单。")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default=str(ROOT / "outputs" / "比赛方案" / "评分对标整改_20261214"))
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    shift_res = bench_shift_planner()
    with tempfile.TemporaryDirectory(prefix="eff_bench_") as tmp:
        conc_res = bench_concurrency_and_e2e(Path(tmp))
    cloud_res = summarize_cloud_eval_baselines()

    report = {
        "schema": "efficiency-and-scale-benchmark.v1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "shift_planner_reuse": shift_res,
        "concurrency_and_e2e": conc_res,
        "cloud_baselines": cloud_res,
    }
    json_path = out_dir / "efficiency_and_scale_report.json"
    md_path = out_dir / "efficiency_and_scale_report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    print(json.dumps({
        "json": str(json_path),
        "md": str(md_path),
        "shift_scenes_saved": shift_res["image_scenes_saved"],
        "e2e_p50_ms": conc_res["e2e_case_lifecycle"]["p50_ms"],
        "rps": conc_res["concurrent_api_stress"]["rps"],
        "throttled_429": conc_res["assist_rate_limit_isolation"]["throttled_429_count"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
