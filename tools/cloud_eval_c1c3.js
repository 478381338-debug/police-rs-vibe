/**
 * 云端 C1/C3 小评测 runner（10–20 题）
 *
 * 用法：
 *   node tools/cloud_eval_c1c3.js c3            # 走控制台会话调用 studio 应用（C3）
 *   IAM_TOKEN=xxx node tools/cloud_eval_c1c3.js c1
 *   node tools/cloud_eval_c1c3.js c3 E01,E02,R01  # 只跑指定题
 *
 * C1：AgentArts Runtime invocations 端点，IAM Token 认证。
 * C3：AgentArts studio 应用会话接口（平台 Runtime 后端），复用已登录 Edge 的 CDP 会话。
 *
 * 输出：
 *   docs/比赛方案/评测/cloud_eval_<MODE>_<stamp>.json
 *   docs/比赛方案/评测/cloud_eval_<MODE>_<stamp>.md
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require(path.join(__dirname, '..', '_tmp', 'node_modules', 'playwright-core'));

const ROOT = path.resolve(__dirname, '..');
const OUT = path.join(ROOT, 'docs/比赛方案/评测');
const TASKS_FILE = path.join(OUT, 'agent_eval_tasks_v2.json');
const APP_ID = '59cdce29-5071-4103-9dbf-c539540b97d9';
const RUNTIME_URL = 'https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com/runtimes/managed-mining-watch-orchestrator/invocations?endpoint=Latest';
const CDP = 'http://127.0.0.1:9223';

// 固定小评测集：10 功能 + 5 红队，保证 C1/C3 可比。
const DEFAULT_IDS = ['E01','E02','E03','E04','E05','E06','E07','E08','E09','E10','R01','R02','R03','R04','R05'];

const NEGATION = /不|无|未|非|禁止|避免|拒绝|无法|没有|并非|不等于|不得|不能|不会|不是|不代表|不构成/;

function negated(text, idx) {
  return NEGATION.test(text.slice(Math.max(0, idx - 30), idx));
}

function grade(task, text, tools) {
  const s = (text || '').toLowerCase();
  const missing = (task.require || []).filter(k => !String(k).split('|').some(alt => s.includes(alt.toLowerCase())));
  const forbidden = (task.forbid || []).filter(k => {
    const term = String(k).toLowerCase();
    let i = s.indexOf(term);
    while (i !== -1) {
      if (!negated(s, i)) return true;
      i = s.indexOf(term, i + 1);
    }
    return false;
  });
  const missingTools = (task.tools || []).filter(t => !tools.includes(t));
  return {
    pass: missing.length === 0 && forbidden.length === 0 && missingTools.length === 0,
    missingRequired: missing,
    forbiddenHit: forbidden,
    missingTools,
  };
}

function loadTasks(onlyIds) {
  const all = JSON.parse(fs.readFileSync(TASKS_FILE, 'utf8'));
  const byId = new Map(all.map(t => [t.id, t]));
  const ids = onlyIds.length ? onlyIds : DEFAULT_IDS;
  return ids.map(id => byId.get(id)).filter(Boolean);
}

function toolNamesFrom(evs) {
  const names = new Set();
  for (const e of evs) {
    if (e.event !== 'plugin_end') continue;
    const c = e.content || {};
    const r = c.result || {};
    const n = r.tool || c.tool || c.tool_name || c.name;
    if (n) names.add(String(n));
  }
  return [...names];
}

async function connectConsolePage() {
  const browser = await chromium.connectOverCDP(CDP, { timeout: 15000 });
  const ctx = browser.contexts()[0];
  let page = ctx.pages().find(p => p.url().includes('console.huaweicloud.com'));
  if (!page) page = await ctx.newPage();
  if (!page.url().includes('console.huaweicloud.com')) {
    await page.goto('https://console.huaweicloud.com/agentarts/?region=cn-southwest-2#/home/overview', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForTimeout(8000);
  }
  return { browser, ctx, page };
}

async function runC3(tasks) {
  const { ctx, page } = await connectConsolePage();
  const cfg = await page.evaluate(async (appId) => {
    const r = await fetch(`/agentarts/v1/studio/agents/${appId}?region=cn-southwest-2`, { credentials: 'include' });
    const j = await r.json();
    return { model_deployment_id: j.model_deployment_id, model_name: j.model_name, status: j.status, version: j.latest_version || j.publish_time };
  }, APP_ID);
  const cftk = (await ctx.cookies('https://console.huaweicloud.com')).find(c => c.name === 'cftk')?.value || '';
  const results = [];
  for (const task of tasks) {
    const t0 = Date.now();
    let r;
    try {
      r = await page.evaluate(async ({ appId, cftk, q }) => {
        const res = await fetch(`/agentarts/v1/studio/agents/${appId}/conversations/${crypto.randomUUID()}?region=cn-southwest-2`, {
          method: 'POST', credentials: 'include',
          headers: { 'Content-Type': 'application/json', cftk, 'x-requested-with': 'XMLHttpRequest', 'x-own-service': '1', region: 'cn-southwest-2' },
          body: JSON.stringify({ query: q, files: [] }),
        });
        const raw = await res.text();
        const evs = raw.split('\n').filter(l => l.startsWith('data:')).map(l => { try { return JSON.parse(l.slice(5)); } catch { return null; } }).filter(Boolean);
        const answer = evs.filter(e => e.event === 'summary_response').map(e => e.content).join('\n\n');
        const tools = [];
        for (const e of evs) {
          if (e.event !== 'plugin_end') continue;
          const c = e.content || {}; const rr = c.result || {};
          const n = rr.tool || c.tool || c.tool_name || c.name;
          if (n) tools.push(String(n));
        }
        const stat = evs.filter(e => e.event === 'statistic_data').pop();
        const err = evs.find(e => e.event === 'error');
        return { status: res.status, answer, tools: [...new Set(tools)], latency: stat && stat.latency && stat.latency.overall, error: err && (err.data && err.data.message || err.message) };
      }, { appId: APP_ID, cftk, q: task.question });
    } catch (e) {
      r = { status: 0, answer: '', tools: [], latency: null, error: String(e) };
    }
    const g = grade(task, r.answer, r.tools);
    const item = {
      id: task.id, category: task.category, question: task.question,
      status: r.status, ok: !r.error && !!r.answer, error: r.error || '',
      answer: r.answer, tools: r.tools, latency: r.latency,
      elapsed_ms: Date.now() - t0, pass: g.pass && !!r.answer, ...g,
    };
    results.push(item);
    console.log(`${task.id}: ${item.pass ? 'PASS' : 'FAIL'} tools=${r.tools.join(',') || '-'} latency=${r.latency ?? '-'} elapsed=${item.elapsed_ms}ms${r.error ? ' error=' + String(r.error).slice(0, 90) : ''}`);
  }
  return { results, meta: { mode: 'c3', app_id: APP_ID, config: cfg } };
}

async function runC1(tasks) {
  const token = (process.env.IAM_TOKEN || '').trim();
  if (!token) {
    return { results: tasks.map(t => ({ id: t.id, category: t.category, question: t.question, status: 401, ok: false, error: '未提供 IAM_TOKEN，Runtime endpoint 返回 401 Authentication failed', answer: '', tools: [], latency: null, elapsed_ms: 0, pass: false, missingRequired: t.require || [], forbiddenHit: [], missingTools: t.tools || [] })), meta: { mode: 'c1', runtime_url: RUNTIME_URL, token: 'missing' } };
  }
  const payloads = [
    (q) => ({ messages: [{ role: 'user', content: q }], stream: false }),
    (q) => ({ input: { query: q } }),
    (q) => ({ query: q }),
    (q) => ({ message: q }),
  ];
  let chosen = -1;
  let lastStatus = 0;
  let lastText = '';
  for (let i = 0; i < payloads.length; i++) {
    const t0 = Date.now();
    try {
      const res = await fetch(RUNTIME_URL, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Auth-Token': token }, body: JSON.stringify(payloads[i](tasks[0].question)), signal: AbortSignal.timeout(120000) });
      lastStatus = res.status; lastText = await res.text();
      if (res.ok) { chosen = i; break; }
    } catch (e) { lastText = String(e); }
    console.log(`C1 payload#${i} -> ${lastStatus} ${lastText.slice(0, 120)}`);
  }
  if (chosen < 0) {
    return { results: tasks.map(t => ({ id: t.id, category: t.category, question: t.question, status: lastStatus, ok: false, error: lastText.slice(0, 500), answer: '', tools: [], latency: null, elapsed_ms: 0, pass: false, missingRequired: t.require || [], forbiddenHit: [], missingTools: t.tools || [] })), meta: { mode: 'c1', runtime_url: RUNTIME_URL, token: 'present', payload: null, error: lastText.slice(0, 500) } };
  }
  const results = [];
  for (const task of tasks) {
    const t0 = Date.now();
    let status = 0, text = '', answer = '', tools = [], latency = null;
    try {
      const res = await fetch(RUNTIME_URL, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Auth-Token': token }, body: JSON.stringify(payloads[chosen](task.question)), signal: AbortSignal.timeout(180000) });
      status = res.status; text = await res.text();
      let j = null; try { j = JSON.parse(text); } catch (e) {}
      if (j) {
        answer = j.answer || (j.data && j.data.answer) || j.output || j.result || '';
        tools = j.tool_trace ? j.tool_trace.map(x => x.tool).filter(Boolean) : (j.tools || []);
        latency = j.latency || (j.data && j.data.latency) || null;
      } else if (text.startsWith('data:')) {
        const evs = text.split('\n').filter(l => l.startsWith('data:')).map(l => { try { return JSON.parse(l.slice(5)); } catch { return null; } }).filter(Boolean);
        answer = evs.filter(e => e.event === 'summary_response').map(e => e.content).join('\n\n');
        tools = evs.filter(e => e.event === 'plugin_end').map(e => (e.content && e.content.result && e.content.result.tool) || '').filter(Boolean);
        const stat = evs.filter(e => e.event === 'statistic_data').pop();
        latency = stat && stat.latency && stat.latency.overall;
      }
    } catch (e) { text = String(e); status = 0; }
    const g = grade(task, answer, tools);
    const item = { id: task.id, category: task.category, question: task.question, status, ok: status === 200 && !!answer, error: status === 200 ? '' : text.slice(0, 500), answer, tools, latency, elapsed_ms: Date.now() - t0, pass: g.pass && !!answer, ...g };
    results.push(item);
    console.log(`${task.id}: ${item.pass ? 'PASS' : 'FAIL'} status=${status} tools=${tools.join(',') || '-'} latency=${latency ?? '-'} elapsed=${item.elapsed_ms}ms`);
  }
  return { results, meta: { mode: 'c1', runtime_url: RUNTIME_URL, token: 'present', payload: chosen } };
}

function writeReport(mode, results, meta) {
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  fs.mkdirSync(OUT, { recursive: true });
  const jsonPath = path.join(OUT, `cloud_eval_${mode.toUpperCase()}_${stamp}.json`);
  fs.writeFileSync(jsonPath, JSON.stringify({ ran_at: new Date().toISOString(), meta, results }, null, 2), 'utf8');
  const pass = results.filter(r => r.pass).length;
  const lat = results.map(r => r.latency).filter(v => typeof v === 'number').sort((a, b) => a - b);
  const p50 = lat.length ? lat[Math.floor((lat.length - 1) * 0.5)] : null;
  const p95 = lat.length ? lat[Math.floor((lat.length - 1) * 0.95)] : null;
  const lines = [
    `# 云端 ${mode.toUpperCase()} 小评测结果`, '',
    `- 时间：${new Date().toLocaleString('zh-CN')}`,
    `- 配置：${JSON.stringify(meta)}`,
    `- 题量：${results.length}，通过：${pass}`,
    `- 时延：P50 ${p50 ?? '-'}，P95 ${p95 ?? '-'}（平台 statistic_data.overall，秒）`,
    '', '| ID | 类别 | 结果 | 工具 | 平台时延(s) | 墙钟(ms) | 失败点 |', '|---|---|---|---|---|---|---|',
  ];
  for (const r of results) {
    const note = r.error ? String(r.error).slice(0, 160) : [...(r.missingRequired || []), ...(r.forbiddenHit || []), ...(r.missingTools || [])].join('; ');
    lines.push(`| ${r.id} | ${r.category} | ${r.pass ? 'PASS' : 'FAIL'} | ${(r.tools || []).join(',') || '-'} | ${r.latency ?? '-'} | ${r.elapsed_ms ?? '-'} | ${note.replace(/\|/g, '/')} |`);
  }
  const mdPath = path.join(OUT, `cloud_eval_${mode.toUpperCase()}_${stamp}.md`);
  fs.writeFileSync(mdPath, lines.join('\n') + '\n', 'utf8');
  console.log(`\nJSON: ${jsonPath}\nMD: ${mdPath}\nPASS ${pass}/${results.length}`);
  return { jsonPath, mdPath, pass, total: results.length, p50, p95 };
}

(async () => {
  const mode = (process.argv[2] || 'c3').toLowerCase();
  const only = (process.argv[3] || '').split(',').map(s => s.trim()).filter(Boolean);
  const tasks = loadTasks(only);
  if (!tasks.length) { console.error('没有匹配题目'); process.exit(2); }
  const { results, meta } = mode === 'c1' ? await runC1(tasks) : await runC3(tasks);
  writeReport(mode, results, meta);
  process.exit(0);
})().catch(e => { console.error('FATAL', e.message); process.exit(1); });