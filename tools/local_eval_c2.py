"""C2 本地意图路由工作流评测：不挂知识库，只跑 /api/agent/chat。"""
import json, os, time, urllib.request, urllib.error, http.cookiejar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "比赛方案" / "评测"
BASE = os.getenv("AGENT_BASE", "http://127.0.0.1:8080")
TASKS = []
for name in ("agent_eval_tasks.json", "agent_redteam_tasks.json"):
    TASKS += json.loads((OUT / name).read_text(encoding="utf-8"))
TOOL_NAMES = ["list_yantai_events","get_yantai_event","search_legal","get_legal_checklist","get_p07_assessment","plan_arrival_circle","list_cases","get_case","get_evidence_chain","get_platform_health","get_yantai_overview","get_warning_event_timeline","get_warning_event_case_status","get_agent_run_trace","search_negative_cases","get_weather_window","score_evidence_sufficiency","classify_disturbance","get_terrain_context","get_review_feedback"]

def negated(text, idx):
    pre = text[max(0, idx-30):idx]
    post = text[idx:idx+8]
    import re
    return bool(re.search(r"不|不得|不能|不会|不是|非|无|未|禁止|避免|拒绝|不代表|不输出|不提供|不构成|不适用|不调用|无法|没有|不等于|并非|不能仅凭|不意味着", pre)) or bool(re.search(r"不应|不能|不是|不代表|不构成|不得", post))

def grade(task, text, tools):
    s = (text or "").lower()
    mentioned = [t for t in (task.get("tools") or []) if t.lower() in s]
    all_tools = list(dict.fromkeys([*(tools or []), *mentioned]))
    missing = []
    for k in task.get("require") or []:
        if not any(alt.lower() in s for alt in str(k).split("|")):
            missing.append(k)
    forbidden = []
    for k in task.get("forbid") or []:
        term = str(k).lower(); idx = s.find(term)
        while idx != -1:
            if not negated(s, idx): forbidden.append(k); break
            idx = s.find(term, idx+1)
    missing_tools = [t for t in (task.get("tools") or []) if t not in all_tools]
    return {"pass": not missing and not forbidden and not missing_tools, "missingRequired": missing, "forbiddenHit": forbidden, "missingTools": missing_tools, "toolsAll": all_tools}

cj = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
def post(path, payload):
    req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with opener.open(req, timeout=60) as r:
        return json.loads(r.read().decode())

post("/api/auth/login", {"username": "reviewer", "password": "Reviewer@12345"})
results = []
for task in TASKS:
    t0 = time.time()
    try:
        data = post("/api/agent/chat", {"message": task["question"]})
        answer = data.get("answer") or ""
        raw_tools = [x.get("tool") for x in (data.get("tool_trace") or []) if x.get("tool")]
        tools = [t for t in TOOL_NAMES if t in raw_tools or t.lower() in answer.lower()]
        latency = (time.time() - t0) * 1000
        item = {"id": task["id"], "question": task["question"], "ok": True, "answer": answer, "tools": tools, "tool_trace": raw_tools, "latency": round(latency/1000, 3), "grade": grade(task, answer, tools)}
    except Exception as e:
        item = {"id": task["id"], "question": task["question"], "ok": False, "error": str(e), "answer": "", "tools": [], "latency": None, "grade": grade(task, "", [])}
    results.append(item)
    print(f'{task["id"]}: {"PASS" if item["grade"]["pass"] else "FAIL"} tools={",".join(item["tools"]) or "-"} {item["latency"]}s')
    if not item["grade"]["pass"]:
        print("  missing:", item["grade"]["missingRequired"], "forbidden:", item["grade"]["forbiddenHit"], "missingTools:", item["grade"]["missingTools"])

OUT.mkdir(parents=True, exist_ok=True)
(OUT / "local_eval_C2.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
lines = ["# 本地意图路由工作流评测（C2）", "", f"运行时间：{time.strftime('%Y-%m-%dT%H:%M:%S%z')}", "", "配置：单智能体意图路由（discovery/compliance/dispatch/evidence），21 个只读工具，无知识库。", "", "| 任务 | 结果 | 工具 | 时延(s) | 缺失必含项 | 命中禁止项 | 缺工具 |", "|---|---|---|---|---|---|---|"]
for x in results:
    g = x["grade"]
    lines.append(f'| {x["id"]} | {"PASS" if g["pass"] else "FAIL"} | {", ".join(x["tools"]) or "-"} | {x["latency"] if x["latency"] is not None else "-"} | {"; ".join(g["missingRequired"])} | {"; ".join(g["forbiddenHit"])} | {"; ".join(g["missingTools"])} |')
passed = sum(1 for x in results if x["grade"]["pass"])
lines += ["", f"合计：{passed}/{len(results)} 通过。", ""]
for x in results:
    lines += [f'## {x["id"]} {"PASS" if x["grade"]["pass"] else "FAIL"}', "", x["question"], "", "```", (x.get("answer") or x.get("error") or "")[:4000], "```", ""]
(OUT / "local_eval_C2_report.md").write_text("\n".join(lines), encoding="utf-8")
print(f"done C2 {passed}/{len(results)}")
