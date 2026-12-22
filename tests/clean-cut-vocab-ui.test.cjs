// Isolated UI E2E test for Clean Cut (纯净粗剪) and Arcane Vocab Sanctum (词表结界).
const { chromium } = require('playwright');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');

let browser;
const submissions = [];
const errors = [];

let vocabState = {
  revision: 'rev1',
  builtin_blocked: [
    { term: '专柜价', group: 'pricing', group_label: '价格与促销', enabled: true },
    { term: '1比1', group: 'counterfeit', group_label: '仿品与货源', enabled: true },
    { term: '现货', group: 'fulfillment', group_label: '库存与履约', enabled: true },
  ],
  builtin_groups: [
    { id: 'pricing', label: '价格与促销', total: 1, enabled: 1 },
    { id: 'counterfeit', label: '仿品与货源', total: 1, enabled: 1 },
    { id: 'fulfillment', label: '库存与履约', total: 1, enabled: 1 },
  ],
  custom_blocked: [],
  custom_allowed: ['万元级别', '穿进专柜毫无压力', '带进专柜毫无压力'],
  disabled_builtin_blocked: [],
  builtin_allowed_rules: [
    { id: 'bai_fen_bai_fabric', title: '百分百 + 面料材质', badge: '拼音豁免', description: '自动豁免面料材质。', examples: ['百分百羊毛'] },
  ],
};

function vocabPayload(extra = {}) {
  const builtinEnabled = vocabState.builtin_blocked.filter(b => b.enabled).length;
  const disabledCount = vocabState.builtin_blocked.length - builtinEnabled;
  return {
    ...vocabState,
    disabled_builtin_blocked: vocabState.builtin_blocked.filter(b => !b.enabled).map(b => b.term),
    stats: {
      builtin_total: vocabState.builtin_blocked.length,
      builtin_enabled: builtinEnabled,
      disabled_builtin_count: disabledCount,
      custom_blocked_count: vocabState.custom_blocked.length,
      active_blocked_count: builtinEnabled + vocabState.custom_blocked.length,
      custom_allowed_count: vocabState.custom_allowed.length,
      builtin_allowed_rules_count: vocabState.builtin_allowed_rules.length,
    },
    ...extra,
  };
}

const cleanCutJob = {
  id: 'clean-job-1',
  title: '羊绒大衣纯净粗剪',
  source_path: 'demo.mp4',
  status: 'completed',
  pipeline_version: 'clean_cut',
  job_type: 'timeline',
  target_seconds: '',
  current_stage: 'render',
  progress: 100,
  runtime: { worker_alive: true },
  stages: [
    { stage_id: 'asr', name: '语音转写与切分', position: 30, status: 'succeeded', progress: 1 },
    { stage_id: 'filter', name: '规则粗筛', position: 65, status: 'succeeded', progress: 1 },
    { stage_id: 'render', name: '合片渲染与字幕', position: 100, status: 'succeeded', progress: 1 },
  ],
  events: [],
  artifacts: [],
  deliverables: { exists: false },
};

const cleanCutClauses = {
  job_id: 'clean-job-1',
  job_type: 'timeline',
  pipeline_version: 'clean_cut',
  ready: true,
  counts: { total: 3, s2_passed: 2, s2_rejected: 1, rescued: 1, usable: 2, rejected_by_s3: 0, s3_pending: 0, s4_selected: 0, s4_rejected: 0 },
  clauses: [
    { id: 0, start: 0, end: 2.5, text: '这件大衣万元级别', s2_usable: true, s2_reason: '', rescued: false, usable: true, order: 0 },
    { id: 1, start: 2.55, end: 2.65, text: '嗯', s2_usable: true, s2_reason: '', rescued: true, usable: true, order: 0 },
    { id: 2, start: 4.0, end: 6.0, text: '直接1比1开发', s2_usable: false, s2_reason: 'hard_vocab', rescued: false, usable: false, order: null },
  ],
};

const server = http.createServer(async (req, res) => {
  const route = new URL(req.url, 'http://localhost').pathname;
  if (route.startsWith('/api/')) {
    res.setHeader('Content-Type', 'application/json');
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : {};
    if (route === '/api/health') return res.end(JSON.stringify({ ok: true, version: '0.1.0' }));
    if (route === '/api/dashboard') return res.end(JSON.stringify({ active: 0, counts: {}, jobs: [cleanCutJob] }));
    if (route === '/api/settings') return res.end(JSON.stringify({ export_dir: '' }));
    if (route === '/api/jianying/drafts') {
      return res.end(JSON.stringify({
        pipeline_versions: ['v1', 'v2', 'v3', 'clean_cut'],
        drafts: [{ id: 'd1', name: '秋装大衣', suggested_title: '秋装大衣-1', recommended_timeline: { path: 'fixture.json', timeline_duration: 180 } }],
        defaults: { target_min: 120, target_max: 180, export_mode: 'segments' },
      }));
    }
    if (route === '/api/jobs' && req.method === 'POST') {
      submissions.push(body);
      return res.end(JSON.stringify({ id: 'created-' + submissions.length, title: body.title || 't', pipeline_version: body.pipeline_version }));
    }
    if (route === '/api/jobs/clean-job-1') return res.end(JSON.stringify(cleanCutJob));
    if (route === '/api/jobs/clean-job-1/clauses') return res.end(JSON.stringify(cleanCutClauses));
    if (route === '/api/rules/vocab' && req.method === 'GET') return res.end(JSON.stringify(vocabPayload()));
    if (route === '/api/rules/vocab/block' && req.method === 'POST') {
      const terms = String(body.text || '').split(/[,，、\n]+/).map(s => s.trim()).filter(Boolean);
      const added = terms.filter(t => !vocabState.custom_blocked.includes(t));
      vocabState.custom_blocked.push(...added);
      return res.end(JSON.stringify(vocabPayload({ added })));
    }
    if (route === '/api/rules/vocab/block' && req.method === 'DELETE') {
      vocabState.custom_blocked = vocabState.custom_blocked.filter(t => t !== body.term);
      return res.end(JSON.stringify(vocabPayload({ removed: [body.term] })));
    }
    if (route === '/api/rules/vocab/allow' && req.method === 'POST') {
      const terms = String(body.text || '').split(/[,，、\n]+/).map(s => s.trim()).filter(Boolean);
      const added = terms.filter(t => !vocabState.custom_allowed.includes(t));
      vocabState.custom_allowed.push(...added);
      return res.end(JSON.stringify(vocabPayload({ added })));
    }
    if (route === '/api/rules/vocab/allow' && req.method === 'DELETE') {
      vocabState.custom_allowed = vocabState.custom_allowed.filter(t => t !== body.term);
      return res.end(JSON.stringify(vocabPayload({ removed: [body.term] })));
    }
    if (route === '/api/rules/vocab/builtin/toggle' && req.method === 'POST') {
      const item = vocabState.builtin_blocked.find(b => b.term === body.term);
      if (item) item.enabled = !item.enabled;
      return res.end(JSON.stringify(vocabPayload({ term: body.term, enabled: item ? item.enabled : true })));
    }
    if (route === '/api/rules/vocab/test' && req.method === 'POST') {
      const text = String(body.text || '');
      const allowed = !text.includes('1比1') && !vocabState.custom_blocked.some(t => text.includes(t));
      return res.end(JSON.stringify({
        text,
        allowed,
        verdict: allowed ? 'pass' : 'block',
        reason: allowed ? '' : 'hard_vocab',
        reason_label: allowed ? '已放行' : '命中禁用词',
        matched_allowed: vocabState.custom_allowed.filter(t => text.includes(t)),
        matched_blocked: allowed ? [] : [{ term: text.includes('1比1') ? '1比1' : vocabState.custom_blocked[0], source: 'builtin_blocked' }],
        matched_builtin_disabled: [],
        matched_pinyin: [],
        summary: allowed ? '优先放行，未命中违禁词' : '触发禁用词拦截',
      }));
    }
    return res.end('{}');
  }
  const file = path.join(root, 'web', route === '/' ? 'index.html' : route);
  if (!file.startsWith(path.join(root, 'web') + path.sep) || !fs.existsSync(file)) { res.statusCode = 404; return res.end(); }
  res.setHeader('Content-Type', ({ '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' })[path.extname(file)] || 'text/plain');
  res.end(fs.readFileSync(file));
});

async function run() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  browser = await chromium.launch({ headless: true, ...(process.env.LIVECUT_BROWSER ? { executablePath: process.env.LIVECUT_BROWSER } : process.platform === 'win32' ? { channel: 'msedge' } : {}) });
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  page.on('pageerror', e => errors.push(e.message));

  // 1. Draft Library clean_cut selection forces merge mode
  await page.goto(origin + '/#/jianying');
  const cleanBtn = page.locator('[data-pipeline-version="clean_cut"]');
  await cleanBtn.waitFor();
  assert.equal((await cleanBtn.textContent()).trim(), '纯净粗剪');
  await cleanBtn.click();
  await page.locator('[data-edit-jianying]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying]').disabled);
  assert.equal(submissions.at(-1).pipeline_version, 'clean_cut');
  assert.equal(submissions.at(-1).export_mode, 'merge');

  // 2. New Job Modal clean_cut selection locks export_mode=merge and hides duration
  await page.goto(origin + '/#/dashboard');
  await page.locator('#newJobButton').click();
  await page.locator('#directPipelineVersion').selectOption('clean_cut');
  assert.equal(await page.locator('#newJobForm [name="export_mode"]').inputValue(), 'merge');
  assert.equal(await page.locator('#newJobForm [name="export_mode"]').isDisabled(), true);
  assert.equal(await page.locator('#directDurationSection').isVisible(), false);
  await page.locator('[data-close-new-job]').first().click();

  // 3. Clean Cut Job Detail hides S3/S4 tabs and displays 纯净粗剪 badge
  await page.goto(origin + '/#/jobs/clean-job-1');
  await page.locator('.clean-cut-tag').waitFor();
  assert.match(await page.locator('.clean-cut-tag').textContent(), /纯净粗剪/);
  assert.equal(await page.locator('#jobWorkflow .stage').count(), 3);
  assert.equal(await page.locator('[data-clause-filter="s3"]').count(), 0);
  assert.equal(await page.locator('[data-clause-filter="s4"]').count(), 0);
  assert.equal(await page.locator('[data-clause-filter="s2"]').count(), 1);
  assert.match(await page.locator('#jobAiConfiguration').textContent(), /零 AI/);

  // 4. Vocab Sanctum panel under #/settings/vocab
  await page.goto(origin + '/#/settings/vocab');
  await page.locator('#vocabSanctumRoot').waitFor();
  assert.equal(await page.locator('#vsStatAllowed').textContent(), '3');
  assert.match(await page.locator('#vsCustomAllowPool').textContent(), /万元级别/);
  assert.match(await page.locator('#vsCustomAllowPool').textContent(), /穿进专柜毫无压力/);

  // Add custom blocked word
  await page.locator('#vsBlockInput').fill('测试禁词A');
  await page.locator('#vsAddBlockBtn').click();
  await page.locator('[data-del-block="测试禁词A"]').waitFor();
  assert.equal(await page.locator('#vsStatBlocked').textContent(), '4');

  // Delete custom blocked word
  await page.locator('[data-del-block="测试禁词A"]').click();
  await page.waitForFunction(() => document.querySelector('#vsStatBlocked').textContent === '3');

  // Toggle builtin word
  await page.locator('[data-toggle-builtin="专柜价"]').click();
  await page.waitForFunction(() => document.querySelector('#vsStatReleased').textContent === '1');

  // Live Mirror test: pass & block
  await page.locator('#vsMirrorInput').fill('这件万元级别，穿进专柜毫无压力');
  await page.locator('#vsMirrorBtn').click();
  await page.locator('.vs-verdict.is-pass').waitFor();

  await page.locator('#vsMirrorInput').fill('穿进专柜毫无压力但是1比1');
  await page.locator('#vsMirrorBtn').click();
  await page.locator('.vs-verdict.is-block').waitFor();

  // Check responsive zero overflow on vocab sanctum
  for (const width of [1024, 768, 390]) {
    await page.setViewportSize({ width, height: 900 });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, 'Vocab overflow ' + width);
  }

  assert.deepEqual(errors, []);
  console.log('Clean Cut & Vocab Sanctum UI E2E passed!');
}

run().catch(e => { console.error(e); process.exitCode = 1; }).finally(async () => { await browser?.close(); server.closeAllConnections(); server.close(); });
