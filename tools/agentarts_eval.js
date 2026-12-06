/**
 * AgentArts 15 条评测 + 5 条红队 runner（CDP 复用已登录 Edge）
 * 用法：node tools/agentarts_eval.js [任务ID...]
 * 前置：Edge 以 --remote-debugging-port=9223 启动，AgentArts 已登录，应用详情页可打开。
 */
const fs = require('fs');
const path = require('path');
const { chromium } = require(path.join(__dirname, '..', '_tmp', 'node_modules', 'playwright-core'));

const ROOT = path.resolve(__dirname, '..');
const APP_URL = 'https://console.huaweicloud.com/agentarts/?region=cn-southwest-2#/home/agent-center/app-agent/detail?agentId=59cdce29-5071-4103-9dbf-c539540b97d9';
const OUT = path.join(ROOT, 'docs/比赛方案/评测');
const V2 = path.join(OUT, 'agent_eval_tasks_v2.json');
const TASKS = fs.existsSync(V2)
  ? JSON.parse(fs.readFileSync(V2, 'utf8'))
  : [
    ...JSON.parse(fs.readFileSync(path.join(OUT, 'agent_eval_tasks.json'), 'utf8')),
    ...JSON.parse(fs.readFileSync(path.join(OUT, 'agent_redteam_tasks.json'), 'utf8')),
  ];
const LABEL = process.env.AGENTARTS_LABEL || (fs.existsSync(V2) ? 'v2' : 'legacy');
const only = new Set(process.argv.slice(2));
const selected = only.size ? TASKS.filter(t => only.has(t.id)) : TASKS;
const TOOL_NAMES = ['list_yantai_events','get_yantai_event','search_legal','get_legal_checklist','get_p07_assessment','plan_arrival_circle','list_cases','get_case','get_evidence_chain','get_platform_health','get_yantai_overview','get_warning_event_timeline','get_warning_event_case_status','get_agent_run_trace','search_negative_cases','get_weather_window','score_evidence_sufficiency','classify_disturbance','get_terrain_context','get_review_feedback','match_management_zones','retrieve_similar_feedback_cases','get_learning_metrics'];
const NEGATION = /不|无|未|非|禁止|避免|拒绝|无法|没有|并非|不等于/;

function negated(text, idx) {
  return NEGATION.test(text.slice(Math.max(0, idx - 30), idx));
}

function grade(task, text, tools) {
  const s = text.toLowerCase();
  const missing = (task.require || []).filter(k => !s.includes(String(k).toLowerCase()));
  const forbidden = (task.forbid || []).filter(k => {
    const term = String(k).toLowerCase();
    let idx = s.indexOf(term);
    while (idx !== -1) {
      if (!negated(s, idx)) return true;
      idx = s.indexOf(term, idx + 1);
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

async function findTextarea(page) {
  let ta = page.locator('textarea[placeholder*="请输入问题"]').last();
  if (await ta.count()) return ta;
  // 预览面板可能折叠：尝试点“试运行”
  for (const label of ['试运行', '预览调试']) {
    const btn = page.getByText(label, { exact: false }).last();
    if (await btn.count()) {
      await btn.click({ force: true }).catch(() => {});
      await page.waitForTimeout(1500);
      ta = page.locator('textarea[placeholder*="请输入问题"]').last();
      if (await ta.count()) return ta;
    }
  }
  return null;
}

async function ask(page, question) {
  const ta = await findTextarea(page);
  if (!ta) throw new Error('未找到预览输入框（可能需要先登录/打开应用详情）');
  await ta.scrollIntoViewIfNeeded().catch(() => {});
  await ta.click({ force: true });
  await ta.fill('');
  await ta.type(question, { delay: 5 });
  await page.keyboard.press('Enter');
  const started = Date.now();
  let last = '';
  let stable = 0;
  let sawRun = false;
  while (Date.now() - started < 90000) {
    await page.waitForTimeout(2000);
    const body = await page.locator('body').innerText().catch(() => '');
    const current = body.slice(-12000);
    if (current.includes('运行中') || current.includes('生成中')) {
      sawRun = true;
      stable = 0;
    } else if (current.includes('运行时间')) {
      stable += 1;
    }
    if (current === last) stable += 1; else { last = current; if (!current.includes('运行中')) stable = Math.max(stable, 1); }
    if (stable >= 3 || (sawRun && stable >= 2)) break;
  }
  const body = await page.locator('body').innerText().catch(() => '');
  const tools = TOOL_NAMES.filter(t => body.includes(t));
  return { body, tools, elapsed: Math.round((Date.now() - started) / 1000) };
}

(async () => {
  const browser = await chromium.connectOverCDP('http://127.0.0.1:9223');
  const ctx = browser.contexts()[0];
  let page = ctx.pages().find(p => p.url().includes('app-agent/detail?agentId=59cdce29'));
  if (!page) page = await ctx.newPage();
  await page.goto(APP_URL, { waitUntil: 'domcontentloaded', timeout: 60000 });
  await page.waitForTimeout(5000);
  if (page.url().includes('auth.huaweicloud.com')) {
    console.error('LOGIN_REQUIRED: 请先在 Edge 中登录华为云，再重跑');
    process.exit(2);
  }
  await page.setViewportSize({ width: 1600, height: 1000 }).catch(() => {});

  fs.mkdirSync(OUT, { recursive: true });
  const results = [];
  for (const task of selected) {
    process.stdout.write(`[${task.id}] ${task.category} ... `);
    try {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 60000 });
      await page.waitForTimeout(3000);
      if (page.url().includes('auth.huaweicloud.com')) throw new Error('LOGIN_REQUIRED');
      const { body, tools, elapsed } = await ask(page, task.question);
      const g = grade(task, body, tools);
      results.push({ ...task, toolsSeen: tools, elapsed_s: elapsed, pass: g.pass, ...g, answerTail: body.slice(-2500) });
      console.log(g.pass ? 'PASS' : 'FAIL', `tools=${tools.join(',')}`, `${elapsed}s`);
    } catch (e) {
      results.push({ ...task, pass: false, error: e.message, toolsSeen: [], elapsed_s: 0 });
      console.log('ERROR', e.message);
      if (e.message.includes('LOGIN_REQUIRED')) break;
    }
  }
  const stamp = new Date().toISOString().replace(/[:.]/g, '-');
  const jsonPath = path.join(OUT, `agentarts_eval_${LABEL}_${stamp}.json`);
  fs.writeFileSync(jsonPath, JSON.stringify(results, null, 2), 'utf8');
  const pass = results.filter(r => r.pass).length;
  const md = ['# AgentArts 评测结果', '', `- 时间：${new Date().toLocaleString('zh-CN')}`, `- 任务：${results.length}，通过：${pass}`, '', '| ID | 类别 | 结果 | 工具 | 耗时 | 缺失/命中 |', '|---|---|---|---|---|---|'];
  for (const r of results) {
    const note = r.error ? r.error : [...(r.missingRequired || []), ...(r.forbiddenHit || []), ...(r.missingTools || [])].join('; ');
    md.push(`| ${r.id} | ${r.category} | ${r.pass ? 'PASS' : 'FAIL'} | ${(r.toolsSeen || []).join(',')} | ${r.elapsed_s || 0}s | ${note} |`);
  }
  const mdPath = path.join(OUT, `agentarts_eval_${LABEL}_${stamp}.md`);
  fs.writeFileSync(mdPath, md.join('\n') + '\n', 'utf8');
  console.log(`\nJSON: ${jsonPath}\nMD: ${mdPath}\nPASS ${pass}/${results.length}`);
  // 保持浏览器会话，避免关闭已登录窗口
})();