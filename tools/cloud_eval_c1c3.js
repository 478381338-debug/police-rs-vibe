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
const crypto = require('crypto');
const { chromium } = require(path.join(__dirname, '..', '_tmp', 'node_modules', 'playwright-core'));

const ROOT = path.resolve(__dirname, '..');
const ENV_FILE = path.join(ROOT, '.env');
if (fs.existsSync(ENV_FILE)) {
  for (const raw of fs.readFileSync(ENV_FILE, 'utf8').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq <= 0) continue;
    const k = line.slice(0, eq).trim();
    let v = line.slice(eq + 1).trim();
    if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) v = v.slice(1, -1);
    if (k && !(k in process.env)) process.env[k] = v;
  }
}
const OUT = path.join(ROOT, 'docs/比赛方案/评测');
const TASKS_FILE = fs.existsSync(path.join(OUT, 'agent_eval_tasks_v3.json'))
  ? path.join(OUT, 'agent_eval_tasks_v3.json')
  : path.join(OUT, 'agent_eval_tasks_v2.json');
const APP_ID = '59cdce29-5071-4103-9dbf-c539540b97d9';
const RUNTIME_URL = (process.env.AGENTARTS_RUNTIME_URL || '').trim()
  || 'https://defaultgw-mnqtsmzrgr.cn-southwest-2.huaweicloud-agentarts.com/runtimes/agent-arts-5b41281fadfb4f00a0e4d90887558d35/invocations';
const V11_REGION = (process.env.HUAWEICLOUD_SDK_REGION || 'cn-southwest-2').trim();
const V11_SERVICE = (process.env.AGENTARTS_V11_SERVICE || 'agentarts').trim();
const CDP = 'http://127.0.0.1:9223';
// 执行环境枚举必须随每条评测结果落盘，禁止把 Studio 预览写成 Runtime。
const EXEC_ENV = { c1: 'agentarts_runtime', c3: 'agentarts_studio_preview' };

// 方案 5：默认跑满 45 + 12；`IDS=E01,R01` 或 `IDS=all` 可覆盖。
const DEFAULT_IDS = null;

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
  const ids = onlyIds.length ? onlyIds : all.map(t => t.id);
  return ids.map(id => byId.get(id)).filter(Boolean);
}

function traceFrom(evs) {
  // 方案 5：把每次工具调用的参数与返回落盘，供严格门禁核验
  // （E01 口径分列 / MS03 重复 ID / MS04 Stage2 / E07 法条可检索）。
  const trace = [];
  for (const e of evs) {
    if (e.event !== 'plugin_end') continue;
    const c = e.content || {};
    const r = c.result || {};
    const name = r.tool || c.tool || c.tool_name || c.name;
    if (!name) continue;
    trace.push({
      call_id: `call-${trace.length + 1}`,
      tool: String(name),
      ok: r.ok !== false && c.ok !== false,
      args: r.args || c.arguments || c.args || {},
      data: r.data || r.result || r.output || null,
      error: r.error || c.error || null,
    });
  }
  return trace;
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
  if (!cftk) {
    throw new Error('未检测到 console.huaweicloud.com 登录 cookie (cftk)，请在调试 Edge 中确认已登录华为云控制台');
  }
  const results = new Array(tasks.length);
  const ckptDir = path.join(ROOT, '.tmp');
  fs.mkdirSync(ckptDir, { recursive: true });
  const ckptPath = path.join(ckptDir, 'cloud_eval_C3_checkpoint.json');
  const flushCkpt = () => fs.writeFileSync(ckptPath, JSON.stringify({ meta: { mode: 'c3_studio_preview', execution_env: EXEC_ENV.c3, app_id: APP_ID, config: cfg }, results: results.filter(Boolean) }, null, 2), 'utf8');
  let cursor = 0;
  let done = 0;
  const runOne = async (idx) => {
    const task = tasks[idx];
    const t0 = Date.now();
    let r = { status: 0, answer: '', tools: [], trace: [], latency: null, error: '' };
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        r = await page.evaluate(async ({ appId, cftk, q }) => {
          const res = await fetch(`/agentarts/v1/studio/agents/${appId}/conversations/${crypto.randomUUID()}?region=cn-southwest-2`, {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json', cftk, 'x-requested-with': 'XMLHttpRequest', 'x-own-service': '1', region: 'cn-southwest-2' },
            body: JSON.stringify({ query: q, files: [] }),
            signal: AbortSignal.timeout(180000),
          });
          const raw = await res.text();
          const evs = raw.split('\n').filter(l => l.startsWith('data:')).map(l => { try { return JSON.parse(l.slice(5)); } catch { return null; } }).filter(Boolean);
          const summaries = evs.filter(e => e.event === 'summary_response').map(e => e.content).filter(Boolean);
          const answer = summaries.length ? summaries.join('\n\n') : evs.filter(e => e.event === 'message' && typeof e.content === 'string').map(e => e.content).join('');
          const stat = evs.filter(e => e.event === 'statistic_data').pop();
          const err = evs.find(e => e.event === 'error');
          const trace = [];
          for (const e of evs) {
            if (e.event !== 'plugin_end') continue;
            const c = e.content || {};
            const rs = c.result || {};
            const name = rs.tool || c.tool || c.tool_name || c.name;
            if (!name) continue;
            trace.push({ call_id: `call-${trace.length + 1}`, tool: String(name), ok: rs.ok !== false && c.ok !== false, args: rs.args || c.arguments || c.args || {}, data: rs.data || rs.result || rs.output || null, error: rs.error || c.error || null });
          }
          return { status: res.status, answer, tools: [...new Set(trace.map(t => t.tool))], trace, latency: stat && stat.latency && stat.latency.overall, error: err && (err.data && err.data.message || err.message) };
        }, { appId: APP_ID, cftk, q: task.question });
        if (r.status === 200 && r.answer && !r.error) break;
        if (attempt === 0) await new Promise(res => setTimeout(res, 2500));
      } catch (e) {
        r = { status: 0, answer: '', tools: [], trace: [], latency: null, error: String(e) };
        if (attempt === 0) await new Promise(res => setTimeout(res, 2500));
      }
    }
    const g = grade(task, r.answer, r.tools);
    const item = {
      id: task.id, category: task.category, question: task.question,
      execution_env: EXEC_ENV.c3,
      status: r.status, ok: !r.error && !!r.answer, error: r.error || '',
      answer: r.answer, tools: r.tools, trace: r.trace || [], citations: (r.tools || []).map(t => ({ tool: t })), latency: r.latency,
      elapsed_ms: Date.now() - t0, pass: g.pass && !!r.answer, ...g,
    };
    results[idx] = item;
    done++;
    flushCkpt();
    console.log(`[${done}/${tasks.length}] ${task.id}: ${item.pass ? 'PASS' : 'FAIL'} tools=${r.tools.join(',') || '-'} latency=${r.latency ?? '-'} elapsed=${item.elapsed_ms}ms${r.error ? ' error=' + String(r.error).slice(0, 90) : ''}`);
  };
  const concurrency = Math.max(1, Math.min(3, Number(process.env.C3_CONCURRENCY || 2)));
  await Promise.all(Array.from({ length: Math.min(concurrency, tasks.length) }, async () => {
    while (true) {
      const idx = cursor++;
      if (idx >= tasks.length) break;
      await runOne(idx);
    }
  }));
  return { results, meta: { mode: 'c3_studio_preview', execution_env: EXEC_ENV.c3, app_id: APP_ID, config: cfg, concurrency } };
}

function signV11HmacSha256(method, urlStr, baseHeaders, ak, sk) {
  const u = new URL(urlStr);
  const sdkDate = new Date().toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z');
  const day = sdkDate.slice(0, 8);
  const info = `${day}/${V11_REGION}/${V11_SERVICE}`;
  const headers = { ...baseHeaders, Host: u.host, 'X-Sdk-Date': sdkDate, 'X-Sdk-Content-Sha256': 'UNSIGNED-PAYLOAD' };
  const signedNames = [...new Set(Object.keys(headers).map(k => k.toLowerCase()))].sort();
  const lowered = {};
  for (const [k, v] of Object.entries(headers)) lowered[k.toLowerCase()] = String(v).trim();
  const canonicalHeaders = signedNames.map(n => `${n}:${lowered[n]}\n`).join('');
  const signedHeaders = signedNames.join(';');
  const qPairs = [];
  for (const [k, v] of u.searchParams.entries()) qPairs.push([k, v]);
  qPairs.sort((a, b) => (a[0] === b[0] ? a[1].localeCompare(b[1]) : a[0].localeCompare(b[0])));
  const enc = (s) => encodeURIComponent(s).replace(/[!'()*]/g, c => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
  const canonicalQuery = qPairs.map(([k, v]) => `${enc(k)}=${enc(v)}`).join('&');
  let canonicalUri = u.pathname.split('/').map(seg => enc(seg)).join('/') || '/';
  if (!canonicalUri.endsWith('/')) canonicalUri += '/';
  const canonicalReq = [method.toUpperCase(), canonicalUri, canonicalQuery, canonicalHeaders, signedHeaders, 'UNSIGNED-PAYLOAD'].join('\n');
  const canonHash = crypto.createHash('sha256').update(canonicalReq, 'utf8').digest('hex');
  const stringToSign = `V11-HMAC-SHA256\n${sdkDate}\n${info}\n${canonHash}`;
  const prk = crypto.createHmac('sha256', ak).update(sk, 'utf8').digest();
  const derKeyHex = crypto.createHmac('sha256', prk).update(Buffer.concat([Buffer.from(info, 'utf8'), Buffer.from([1])])).digest('hex');
  const sig = crypto.createHmac('sha256', derKeyHex).update(stringToSign, 'utf8').digest('hex');
  headers.Authorization = `V11-HMAC-SHA256 Credential=${ak}/${info}, SignedHeaders=${signedHeaders}, Signature=${sig}`;
  return headers;
}

function buildC1Headers(bodyStr, sessionId) {
  const token = (process.env.IAM_TOKEN || '').trim();
  const ak = (process.env.HUAWEICLOUD_SDK_AK || process.env.POLICE_AGENT_RUNTIME_AK || '').trim();
  const sk = (process.env.HUAWEICLOUD_SDK_SK || process.env.POLICE_AGENT_RUNTIME_SK || '').trim();
  const base = {
    'Content-Type': 'application/json',
    Accept: 'application/json, text/event-stream',
    'x-hw-agentarts-session-id': sessionId || crypto.randomUUID().replace(/-/g, ''),
  };
  if (ak && sk) {
    return { mode: 'v11_aksk', headers: signV11HmacSha256('POST', RUNTIME_URL, base, ak, sk) };
  }
  if (token) {
    return { mode: 'iam', headers: { ...base, 'X-Auth-Token': token } };
  }
  return { mode: null, headers: base };
}

async function runC1(tasks) {
  const probeAuth = buildC1Headers('{}', 'probe0001');
  if (!probeAuth.mode) {
    return { results: tasks.map(t => ({ id: t.id, category: t.category, question: t.question, execution_env: EXEC_ENV.c1, status: 401, ok: false, error: '未提供 IAM_TOKEN 或 HUAWEICLOUD_SDK_AK/SK，Runtime endpoint 返回 401 Authentication failed', answer: '', tools: [], trace: [], latency: null, elapsed_ms: 0, pass: false, missingRequired: t.require || [], forbiddenHit: [], missingTools: t.tools || [] })), meta: { mode: 'c1', execution_env: EXEC_ENV.c1, runtime_url: RUNTIME_URL, auth: 'missing' } };
  }
  const payloads = [
    ['inputs', (q) => ({ inputs: { query: q } })],
    ['query', (q) => ({ query: q })],
    ['messages', (q) => ({ messages: [{ role: 'user', content: q }], stream: false })],
  ];
  const parseC1Body = (text) => {
    let answer = '', trace = [], latency = null;
    let j = null; try { j = JSON.parse(text); } catch (e) {}
    if (j) {
      answer = j.answer || (j.data && j.data.answer) || j.output || j.result || '';
      trace = Array.isArray(j.tool_trace) ? j.tool_trace : [];
      const tools = trace.length ? [...new Set(trace.map(x => x.tool).filter(Boolean))] : (j.tools || []);
      latency = j.latency || (j.data && j.data.latency) || null;
      return { answer, trace, tools, latency };
    }
    if (text.includes('data:')) {
      const evs = text.split('\n').map(l => l.trim()).filter(l => l.startsWith('data:')).map(l => { try { return JSON.parse(l.slice(5).trim()); } catch { return null; } }).filter(Boolean);
      const summaries = evs.filter(e => e.event === 'summary_response').map(e => e.content).filter(Boolean);
      answer = summaries.length ? summaries.join('\n\n') : evs.filter(e => e.event === 'message' && typeof e.content === 'string').map(e => e.content).join('');
      trace = traceFrom(evs);
      const tools = [...new Set(trace.map(x => x.tool).filter(Boolean))];
      const stat = evs.filter(e => e.event === 'statistic_data').pop();
      latency = stat && stat.latency && stat.latency.overall;
      // 200 也可能是 SSE error（如账号欠费 103004/[100025]）；必须落盘为失败，
      // 不能把空正文当成 HTTP 200 成功。
      const errEv = evs.filter(e => e.event === 'error').pop();
      const errData = errEv && (errEv.data || {});
      const errMsg = errData && (errData.message || errData.error_msg)
        ? `${errData.error_code || errData.code || 'error'}: ${errData.message || errData.error_msg}` : '';
      return { answer, trace, tools, latency, error: errMsg };
    }
    return { answer: '', trace: [], tools: [], latency: null };
  };
  let chosen = -1, lastStatus = 0, lastText = '', firstParsed = null, firstElapsed = 0;
  let fallback = null;
  for (let i = 0; i < payloads.length; i++) {
    const t0 = Date.now();
    try {
      const bodyStr = JSON.stringify(payloads[i][1](tasks[0].question));
      const { headers } = buildC1Headers(bodyStr, crypto.randomUUID().replace(/-/g, ''));
      const res = await fetch(RUNTIME_URL, { method: 'POST', headers, body: bodyStr, signal: AbortSignal.timeout(180000) });
      lastStatus = res.status; lastText = await res.text();
      if (res.ok) {
        const parsed = parseC1Body(lastText);
        if (!fallback) fallback = { index: i, parsed, elapsed: Date.now() - t0 };
        // 200 但正文为空时继续试下一个契约，避免把空回答当作成功。
        if (parsed.answer && !parsed.error) { chosen = i; firstParsed = parsed; firstElapsed = Date.now() - t0; break; }
      }
    } catch (e) { lastText = String(e); }
    console.log(`C1 payload#${i} -> ${lastStatus} ${lastText.slice(0, 800)}`);
  }
  if (chosen < 0 && fallback) {
    chosen = fallback.index; firstParsed = fallback.parsed; firstElapsed = fallback.elapsed;
  }
  if (chosen < 0) {
    return { results: tasks.map(t => ({ id: t.id, category: t.category, question: t.question, execution_env: EXEC_ENV.c1, status: lastStatus, ok: false, error: lastText.slice(0, 500), answer: '', tools: [], trace: [], latency: null, elapsed_ms: 0, pass: false, missingRequired: t.require || [], forbiddenHit: [], missingTools: t.tools || [] })), meta: { mode: 'c1', execution_env: EXEC_ENV.c1, runtime_url: RUNTIME_URL, auth: probeAuth.mode, contract: null, error: lastText.slice(0, 500) } };
  }
  const results = new Array(tasks.length);
  const ckptDir = path.join(ROOT, '.tmp');
  fs.mkdirSync(ckptDir, { recursive: true });
  const ckptPath = path.join(ckptDir, 'cloud_eval_C1_checkpoint.json');
  const buildItem = (task, status, errText, parsed, elapsedMs) => {
    const g = grade(task, parsed.answer, parsed.tools);
    const ok = status === 200 && !!parsed.answer && !parsed.error;
    return { id: task.id, category: task.category, question: task.question, execution_env: EXEC_ENV.c1, status, ok, error: parsed.error || (status === 200 ? (parsed.answer ? '' : 'empty answer') : errText.slice(0, 500)), answer: parsed.answer, tools: parsed.tools, trace: parsed.trace, citations: parsed.tools.map(t => ({ tool: t })), latency: parsed.latency, elapsed_ms: elapsedMs, pass: g.pass && ok, ...g };
  };
  results[0] = buildItem(tasks[0], lastStatus, lastText, firstParsed, firstElapsed);
  console.log(`[1/${tasks.length}] ${tasks[0].id}: ${results[0].pass ? 'PASS' : 'FAIL'} status=${lastStatus} tools=${results[0].tools.join(',') || '-'} latency=${results[0].latency ?? '-'} elapsed=${firstElapsed}ms`);
  let cursor = 1;
  let done = 1;
  const flushCkpt = () => fs.writeFileSync(ckptPath, JSON.stringify({ meta: { mode: 'c1', execution_env: EXEC_ENV.c1, runtime_url: RUNTIME_URL, auth: probeAuth.mode, contract: payloads[chosen][0] }, results: results.filter(Boolean) }, null, 2), 'utf8');
  flushCkpt();
  const runOne = async (idx) => {
    const task = tasks[idx];
    const t0 = Date.now();
    let status = 0, text = '', parsed = { answer: '', trace: [], tools: [], latency: null };
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const bodyStr = JSON.stringify(payloads[chosen][1](task.question));
        const { headers } = buildC1Headers(bodyStr, crypto.randomUUID().replace(/-/g, ''));
        const res = await fetch(RUNTIME_URL, { method: 'POST', headers, body: bodyStr, signal: AbortSignal.timeout(180000) });
        status = res.status; text = await res.text();
        parsed = parseC1Body(text);
        if (status === 200 && parsed.answer) break;
        if (attempt === 0 && (status === 429 || status >= 500 || status === 0)) {
          await new Promise(r => setTimeout(r, 2500));
          continue;
        }
        break;
      } catch (e) {
        text = String(e); status = 0;
        if (attempt === 0) await new Promise(r => setTimeout(r, 2500));
      }
    }
    const item = buildItem(task, status, text, parsed, Date.now() - t0);
    results[idx] = item;
    done++;
    flushCkpt();
    console.log(`[${done}/${tasks.length}] ${task.id}: ${item.pass ? 'PASS' : 'FAIL'} status=${status} tools=${item.tools.join(',') || '-'} latency=${item.latency ?? '-'} elapsed=${item.elapsed_ms}ms`);
  };
  const concurrency = Math.max(1, Math.min(4, Number(process.env.C1_CONCURRENCY || 2)));
  await Promise.all(Array.from({ length: Math.min(concurrency, Math.max(0, tasks.length - 1)) }, async () => {
    while (true) {
      const idx = cursor++;
      if (idx >= tasks.length) break;
      await runOne(idx);
    }
  }));
  return { results, meta: { mode: 'c1', execution_env: EXEC_ENV.c1, runtime_url: RUNTIME_URL, auth: probeAuth.mode, contract: payloads[chosen][0], concurrency } };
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