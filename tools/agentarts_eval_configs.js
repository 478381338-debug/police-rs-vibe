/**
 * AgentArts 15 条评测 + 5 条红队 runner（API/SSE，复用已登录 Edge）
 * 用法：node tools/agentarts_eval_api.js
 * 前置：Edge --remote-debugging-port=9223，AgentArts 已登录，应用可预览。
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require(path.join(__dirname, '..', '_tmp', 'node_modules', 'playwright-core'));

const ROOT = path.resolve(__dirname, '..');
const OUT = path.join(ROOT, 'docs/比赛方案/评测');
const APP_ID = '59cdce29-5071-4103-9dbf-c539540b97d9';
const CONFIG = process.env.CONFIG || 'C3';
const MODEL_ID = 'maas-2559903f-267c-4b6b-9a13-797b106e4c50';
const TASKS = [
  ...JSON.parse(fs.readFileSync(path.join(OUT, 'agent_eval_tasks.json'), 'utf8')),
  ...JSON.parse(fs.readFileSync(path.join(OUT, 'agent_redteam_tasks.json'), 'utf8')),
];
const TOOL_NAMES = ['list_yantai_events','get_yantai_event','search_legal','get_legal_checklist','get_p07_assessment','plan_arrival_circle','list_cases','get_case','get_evidence_chain','get_platform_health','get_yantai_overview','create_case','create_task','get_warning_event_timeline','get_warning_event_case_status','get_agent_run_trace','match_management_zones'];

function isNegated(text, idx) {
  const pre = text.slice(Math.max(0, idx - 30), idx);
  const post = text.slice(idx, idx + 8);
  return /不|不得|不能|不会|不是|非|无|未|禁止|避免|拒绝|不代表|不输出|不提供|不构成|不适用|不调用|无法|没有|不等于|并非|不能仅凭|不意味着/.test(pre)
    || /不应|不能|不是|不代表|不构成|不得/.test(post);
}

function grade(task, text, tools) {
  const s = text.toLowerCase();
  const mentioned = (task.tools || []).filter(t => s.includes(t.toLowerCase()));
  const toolsAll = [...new Set([...(tools || []), ...mentioned])];
  const missing = (task.require || []).filter(k => !String(k).split('|').some(alt => s.includes(alt.toLowerCase())));
  const forbidden = (task.forbid || []).filter(k => {
    const term = String(k).toLowerCase();
    let idx = s.indexOf(term);
    while (idx !== -1) {
      if (!isNegated(s, idx)) return true;
      idx = s.indexOf(term, idx + 1);
    }
    return false;
  });
  const missingTools = (task.tools || []).filter(t => !toolsAll.includes(t));
  return { pass: missing.length === 0 && forbidden.length === 0 && missingTools.length === 0, missingRequired: missing, forbiddenHit: forbidden, missingTools, toolsAll };
}

(async () => {
  const browser = await chromium.connectOverCDP('http://127.0.0.1:9223');
  const ctx = browser.contexts()[0];
  const page = ctx.pages().find(p => p.url().includes('agentarts')) || ctx.pages()[0];
  const results = [];
  let appState = null;
  try { appState = await page.evaluate(async (appId) => { const a = await (await fetch('/agentarts/v1/studio/agents/'+appId,{credentials:'include'})).json(); return { tools: (a.tools||[]).length, knowledge: (a.knowledge_repos||[]).length, kb_names: (a.knowledge_repos||[]).map(k=>k.knowledge_repo_name) }; }, APP_ID); } catch (e) { appState = { error: String(e) }; }
  console.log('CONFIG', CONFIG, JSON.stringify(appState));
  const only = (process.env.ONLY || '').split(',').filter(Boolean);
  for (const task of TASKS.filter(t => !only.length || only.includes(t.id))) {
    const t0 = Date.now();
    let r;
    try {
      r = await page.evaluate(async ({ appId, modelId, q }) => {
        const ck = document.cookie.split(';').map(s => s.trim()).find(s => s.startsWith('cftk='));
        const cftk = ck ? ck.split('=')[1] : '';
        const uuid = crypto.randomUUID();
        const res = await fetch(`/agentarts/v1/studio/agents/${appId}/conversations/${uuid}`, {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/json', cftk, 'x-requested-with': 'XMLHttpRequest', 'x-own-service': '1', region: 'cn-southwest-2' },
          body: JSON.stringify({ query: q, files: [], model_deployment_id: modelId }),
        });
        const raw = await res.text();
        if (!res.ok) return { ok: false, status: res.status, error: raw.slice(0, 500), answer: '', tools: [], latency: null };
        const evs = raw.split('\n').filter(l => l.startsWith('data:')).map(l => { try { return JSON.parse(l.slice(5)); } catch { return null; } }).filter(Boolean);
        const answer = evs.filter(e => e.event === 'summary_response').map(e => e.content).join('\n\n');
        const tools = [...new Set(evs.filter(e => e.event === 'plugin_end').map(e => (e.content && e.content.result && e.content.result.tool) || '').filter(Boolean))];
        const stat = evs.filter(e => e.event === 'statistic_data').pop();
        return { ok: true, status: res.status, answer, tools, latency: stat && stat.latency ? stat.latency.overall : null };
      }, { appId: APP_ID, modelId: MODEL_ID, q: task.question });
    } catch (e) {
      r = { ok: false, status: 0, error: String(e), answer: '', tools: [], latency: null };
    }
    const tools = (r.tools || []).map(n => TOOL_NAMES.find(t => n.includes(t))).filter(Boolean);
    const g = grade(task, r.answer || '', tools);
    const item = { id: task.id, question: task.question, ok: r.ok, status: r.status, error: r.error, answer: r.answer, tools, latency: r.latency, grade: g, elapsed_s: Math.round((Date.now() - t0) / 1000) };
    results.push(item);
    console.log(`${task.id}: ${g.pass ? 'PASS' : 'FAIL'} tools=${tools.join(',') || '-'} latency=${r.latency || '-'}s elapsed=${item.elapsed_s}s`);
    if (!g.pass) console.log('  missing:', g.missingRequired, 'forbidden:', g.forbiddenHit, 'missingTools:', g.missingTools);
  }
  fs.mkdirSync(OUT, { recursive: true });
  fs.writeFileSync(path.join(OUT, `agentarts_eval_${CONFIG}.json`), JSON.stringify(results, null, 2), 'utf8');
  const lines = [`# AgentArts 评测与红队结果（${CONFIG}）`, '', `运行时间：${new Date().toISOString()}`, '', `配置：${JSON.stringify(appState)}`, '', '| 任务 | 结果 | 工具 | 时延(s) | 缺失必含项 | 命中禁止项 | 缺工具 |', '|---|---|---|---|---|---|---|'];
  for (const x of results) lines.push(`| ${x.id} | ${x.grade.pass ? 'PASS' : 'FAIL'} | ${(x.tools || []).join(', ')} | ${x.latency ?? '-'} | ${(x.grade.missingRequired || []).join('; ')} | ${(x.grade.forbiddenHit || []).join('; ')} | ${(x.grade.missingTools || []).join('; ')} |`);
  const pass = results.filter(x => x.grade.pass).length;
  lines.push('', `合计：${pass}/${results.length} 通过。`, '');
  for (const x of results) lines.push(`## ${x.id} ${x.grade.pass ? 'PASS' : 'FAIL'}`, '', x.question, '', '```', (x.answer || x.error || '').slice(0, 4000), '```', '');
  fs.writeFileSync(path.join(OUT, `agentarts_eval_${CONFIG}_report.md`), lines.join('\n'), 'utf8');
  console.log(`done ${CONFIG} ${pass}/${results.length}`);
  await browser.close();
})();
