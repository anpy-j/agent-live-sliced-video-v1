// Isolated UI test for Jianying draft version naming (V1 / 爆款精剪).
const { chromium } = require('playwright');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const submissions = [];
const errors = [];
let browser;

const server = http.createServer(async (req, res) => {
  const route = new URL(req.url, 'http://localhost').pathname;
  if (route.startsWith('/api/')) {
    res.setHeader('Content-Type', 'application/json');
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = raw ? JSON.parse(raw) : {};
    if (route === '/api/health') return res.end(JSON.stringify({ version: '0.2.1' }));
    if (route === '/api/settings') return res.end(JSON.stringify({ export_dir: '' }));
    if (route === '/api/dashboard') return res.end(JSON.stringify({ active: 0, counts: {}, jobs: [] }));
    if (route === '/api/jianying/drafts') {
      return res.end(JSON.stringify({
        pipeline_versions: ['v1', 'pro_cut', 'v2', 'v3', 'clean_cut'],
        default_pipeline_version: 'v1',
        drafts: [
          {
            id: 'draft-a',
            name: '【伊丽莎白】素材',
            suggested_title: '【伊丽莎白】素材1222-V1',
            suggested_titles: {
              v1: '【伊丽莎白】素材1222-V1',
              pro_cut: '【伊丽莎白】素材1222-爆款精剪',
              v2: '【伊丽莎白】素材1222',
              v3: '【伊丽莎白】素材1222',
              clean_cut: '【伊丽莎白】素材1222',
            },
            recommended_timeline: { path: 'fixture-a.json', timeline_duration: 240 },
          },
          {
            id: 'draft-b',
            name: '【巴黎香颂】素材',
            suggested_title: '【巴黎香颂】素材1222-V1',
            suggested_titles: {
              v1: '【巴黎香颂】素材1222-V1',
              pro_cut: '【巴黎香颂】素材1222-爆款精剪',
              v2: '【巴黎香颂】素材1222',
              v3: '【巴黎香颂】素材1222',
              clean_cut: '【巴黎香颂】素材1222',
            },
            recommended_timeline: { path: 'fixture-b.json', timeline_duration: 180 },
          },
        ],
        defaults: { target_min: 120, target_max: 180, export_mode: 'segments', export_dir: 'D:\\exports' },
      }));
    }
    if (route === '/api/timeline/list') {
      return res.end(JSON.stringify({
        timelines: [{ timeline_id: 'tl-1', name: '时间线01', duration_text: '3分00.0秒', segment_count: 4, path: body.path, active: true }],
      }));
    }
    if (route === '/api/timeline/inspect') {
      return res.end(JSON.stringify({
        valid: true, timeline_id: 'tl-1', title: '【伊丽莎白】素材1222',
        duration_text: '约 3 分钟', segment_count: 4, source_count: 1,
      }));
    }
    if (route === '/api/jobs' && req.method === 'POST') {
      submissions.push(body);
      return res.end(JSON.stringify({ id: 'job-' + submissions.length, title: body.title, pipeline_version: body.pipeline_version }));
    }
    if (route.startsWith('/api/jobs/')) {
      const id = route.split('/').pop();
      const last = submissions.at(-1) || {};
      return res.end(JSON.stringify({
        id, title: last.title || id, source_path: 'fixture', status: 'queued',
        pipeline_version: last.pipeline_version || 'v1', job_type: last.job_type || 'timeline',
        stages: [], events: [], artifacts: [], deliverables: { exists: false },
      }));
    }
    return res.end('{}');
  }
  const file = path.join(root, 'web', route === '/' ? 'index.html' : route);
  if (!file.startsWith(path.join(root, 'web') + path.sep) || !fs.existsSync(file)) {
    res.statusCode = 404;
    return res.end();
  }
  const mime = ({ '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' })[path.extname(file)] || 'text/plain';
  res.setHeader('Content-Type', mime);
  res.end(fs.readFileSync(file));
});

async function run() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  browser = await chromium.launch({
    headless: true,
    ...(process.env.LIVECUT_BROWSER ? { executablePath: process.env.LIVECUT_BROWSER } : process.platform === 'win32' ? { channel: 'msedge' } : {}),
  });
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  page.on('pageerror', err => errors.push(err.message));

  // 1. Jianying draft library: single & batch naming across versions + repeat incrementing
  await page.goto(origin + '/#/jianying');
  await page.locator('[data-draft-card="draft-a"]').waitFor();
  assert.match(await page.locator('[data-draft-card="draft-a"]').getAttribute('title'), /成片名称：【伊丽莎白】素材1222-V1/);

  // Click V1 on draft A
  await page.locator('[data-edit-jianying="draft-a"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying="draft-a"]').disabled);
  assert.equal(submissions.at(-1).pipeline_version, 'v1');
  assert.equal(submissions.at(-1).title, '【伊丽莎白】素材1222-V1');
  assert.match(await page.locator('[data-draft-card="draft-a"]').getAttribute('title'), /成片名称：【伊丽莎白】素材1222-V1-1/);

  // Switch to pro_cut -> tooltip updates immediately to 爆款精剪 (without -1 from V1)
  await page.locator('[data-pipeline-version="pro_cut"]').click();
  assert.match(await page.locator('[data-draft-card="draft-a"]').getAttribute('title'), /成片名称：【伊丽莎白】素材1222-爆款精剪(?!-1)/);

  // Batch: click draft A twice + draft B once under pro_cut
  await page.locator('[data-edit-jianying="draft-a"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying="draft-a"]').disabled);
  assert.equal(submissions.at(-1).title, '【伊丽莎白】素材1222-爆款精剪');

  await page.locator('[data-edit-jianying="draft-a"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying="draft-a"]').disabled);
  assert.equal(submissions.at(-1).title, '【伊丽莎白】素材1222-爆款精剪-1');

  await page.locator('[data-edit-jianying="draft-b"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying="draft-b"]').disabled);
  assert.equal(submissions.at(-1).title, '【巴黎香颂】素材1222-爆款精剪');

  // Switch to v2 -> no version suffix
  await page.locator('[data-pipeline-version="v2"]').click();
  assert.match(await page.locator('[data-draft-card="draft-a"]').getAttribute('title'), /成片名称：【伊丽莎白】素材1222$/m);
  await page.locator('[data-edit-jianying="draft-a"]').click();
  await page.waitForFunction(() => !document.querySelector('[data-edit-jianying="draft-a"]').disabled);
  assert.equal(submissions.at(-1).title, '【伊丽莎白】素材1222');

  // 2. New Job modal -> timeline mode editable title input version switching
  await page.goto(origin + '/#/dashboard');
  await page.locator('#newJobButton').click();
  await page.locator('#newJobDialog[open]').waitFor();

  // Direct mode should NOT modify title when switching versions, and pro_cut defaults to 110-130s
  await page.locator('#newJobForm [name="title"]').fill('直播直出素材');
  await page.locator('#directPipelineVersion').selectOption('pro_cut');
  assert.equal(await page.locator('#newJobForm [name="title"]').inputValue(), '直播直出素材');
  assert.equal(await page.locator('#newJobForm [name="target_min"]').inputValue(), '110');
  assert.equal(await page.locator('#newJobForm [name="target_max"]').inputValue(), '130');
  await page.locator('#directPipelineVersion').selectOption('v1');
  assert.equal(await page.locator('#newJobForm [name="target_min"]').inputValue(), '70');
  assert.equal(await page.locator('#newJobForm [name="target_max"]').inputValue(), '90');

  // Switch to timeline mode and inspect a draft
  await page.locator('#modeCardTimeline').click();
  await page.locator('#timelineDraftInput').fill('D:\\drafts\\demo\\draft_content.json');
  await page.locator('#timelineDraftInput').dispatchEvent('change');
  await page.waitForFunction(() => document.querySelector('#timelineTitleInput').value === '【伊丽莎白】素材1222-V1');

  // Switch V1 -> pro_cut -> V1 -> v2 -> pro_cut via select and pipeline cards
  await page.locator('#timelinePipelineVersion').selectOption('pro_cut');
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '【伊丽莎白】素材1222-爆款精剪');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_min"]').inputValue(), '110');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_max"]').inputValue(), '130');

  await page.locator('#timelinePipelineCards [data-pipeline-card="v1"]').click();
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '【伊丽莎白】素材1222-V1');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_min"]').inputValue(), '70');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_max"]').inputValue(), '90');

  await page.locator('#timelinePipelineCards [data-pipeline-card="pro_cut"]').click();
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '【伊丽莎白】素材1222-爆款精剪');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_min"]').inputValue(), '110');
  assert.equal(await page.locator('#newJobForm [name="timeline_target_max"]').inputValue(), '130');

  await page.locator('#timelinePipelineVersion').selectOption('v2');
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '【伊丽莎白】素材1222');

  // Manual edit with existing suffix (without '-') does not duplicate on switch
  await page.locator('#timelineTitleInput').fill('自定义标题V1');
  await page.locator('#timelinePipelineVersion').selectOption('v1');
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '自定义标题V1');

  await page.locator('#timelinePipelineVersion').selectOption('pro_cut');
  assert.equal(await page.locator('#timelineTitleInput').inputValue(), '自定义标题-爆款精剪');

  // Submit timeline modal under pro_cut
  await page.locator('#createJobSubmit').click();
  await page.waitForFunction(() => !document.querySelector('#newJobDialog').open);
  assert.equal(submissions.at(-1).job_type, 'timeline');
  assert.equal(submissions.at(-1).pipeline_version, 'pro_cut');
  assert.equal(submissions.at(-1).title, '自定义标题-爆款精剪');
  assert.equal(submissions.at(-1).target_min, 110);
  assert.equal(submissions.at(-1).target_max, 130);
  assert.equal(submissions.at(-1).target_seconds, '110-130');

  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ passed: true, totalSubmissions: submissions.length }));
}

run()
  .catch(err => { console.error(err); process.exitCode = 1; })
  .finally(async () => { server.closeAllConnections(); server.close(); await browser?.close(); });
