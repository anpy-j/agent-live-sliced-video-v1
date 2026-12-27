(function () {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));

  const VERDICT_META = {
    pass: { label: '可直接发', cls: 'pass' },
    minor_fix: { label: '微调后发', cls: 'minor_fix' },
    rework: { label: '建议返工', cls: 'rework' },
  };
  const STATUS_META = {
    stabilizing: { label: '等待中', cls: 'running' },
    transcribing: { label: '转写中', cls: 'running' },
    reviewing: { label: 'AI 终审中', cls: 'running' },
    done: { label: '已完成', cls: 'done' },
    failed: { label: '终审失败', cls: 'failed' },
  };
  const SOURCE_LABELS = { watcher: '自动监听', folder: '目录批量', manual: '手动' };
  const DIM_META = [
    ['structure', '整体结构'],
    ['order', '段落顺序'],
    ['copywriting', '话术质量'],
    ['compliance', '合规安全'],
  ];
  const SEV_META = {
    critical: { label: '必改', cls: 'critical' },
    warning: { label: '建议', cls: 'warning' },
    tip: { label: '优化', cls: 'tip' },
  };

  let root = null;
  let pollTimer = null;
  let mounted = false;
  let state = {
    config: {
      watch_enabled: false,
      watch_dir: '',
      watch_only_new: true,
      enable_compliance: true,
      allow_asr_fallback: false,
      review_ai_provider: '',
      review_ai_model: '',
    },
    models: {
      default_provider: 'auto',
      default_model: 'auto',
      default_label: 'auto',
      options: [],
    },
    watcher: null,
    queueLength: 0,
    items: [],
    counts: { all: 0, rework: 0, minor_fix: 0, pass: 0, running: 0, failed: 0 },
    filter: 'all',
    selectedId: null,
    detail: null,
    detailSignature: '',
    listSignature: '',
    rebuildDrafts: {},
  };

  function showToast(msg) {
    if (typeof window.toast === 'function') window.toast(msg);
  }

  async function req(path, options = {}) {
    const res = await fetch(path, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const ct = res.headers.get('content-type') || '';
    if (!ct.includes('application/json')) {
      throw new Error('后台服务未响应 JSON，请重启 LiveCut 本地服务');
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
    return data;
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.round(Number(sec || 0)));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
  }

  function fmtMsRange(startMs, endMs) {
    const s = Math.max(0, Number(startMs || 0)) / 1000;
    const e = Math.max(0, Number(endMs || 0)) / 1000;
    if (!s && !e) return '';
    return `${fmtDur(s)}-${fmtDur(e)}`;
  }

  function baseName(p) {
    if (!p) return '';
    return String(p).replace(/\\/g, '/').split('/').pop() || '';
  }

  function stripExt(name) {
    return String(name || '').replace(/\.[^.]+$/, '') || '未命名';
  }

  function transcriptSourceBadgeHtml(item) {
    const src = item?.transcript_source;
    if (src === 'subtitle') {
      let fmt = String(item.subtitle_format || '').trim().toLowerCase();
      if (fmt && !fmt.startsWith('.')) fmt = `.${fmt}`;
      return `<span class="rv-ts-tag rv-ts-sub">直读 ${esc(fmt || '.srt')}</span>`;
    }
    if (src === 'asr') {
      return '<span class="rv-ts-tag rv-ts-asr">语音转写</span>';
    }
    return '';
  }

  function modelBadgeHtml(item) {
    const label = String(item?.used_ai_label || '').trim() || (
      item?.used_ai_provider && item?.used_ai_model
        ? `${item.used_ai_provider} / ${item.used_ai_model}`
        : String(item?.used_ai_provider || item?.used_ai_model || '').trim()
    );
    if (!label) return '';
    return `<span class="rv-cat-tag rv-model-tag" title="实际终审模型：${esc(label)}">模型：${esc(label)}</span>`;
  }

  function copyText(text, successMsg) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(
        () => showToast(successMsg),
        () => {
          const ta = document.createElement('textarea');
          ta.value = text;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
          showToast(successMsg);
        }
      );
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    showToast(successMsg);
    return Promise.resolve();
  }

  function getEffectiveRebuildPlan(item) {
    if (!item || item.status !== 'done') return null;
    const rawPlan = item?.result?.rebuild_plan;
    if (rawPlan && typeof rawPlan === 'object' && (Array.isArray(rawPlan.clips) || Array.isArray(rawPlan.dropped))) {
      return rawPlan;
    }
    const clauses = Array.isArray(item.clauses) ? item.clauses : [];
    const enableComp = item.enable_compliance !== false;
    const clips = [];
    const dropped = [];
    let estimatedMs = 0;
    clauses.forEach((c, idx) => {
      const text = String(c?.text || '').trim();
      const startMs = Number(c?.start_ms || 0);
      const endMs = Number(c?.end_ms || 0);
      const hasComp = enableComp && Array.isArray(c?.compliance_hits) && c.compliance_hits.length > 0;
      const entry = {
        clause_index: idx + 1,
        start_ms: startMs,
        end_ms: endMs,
        timecode: c?.timecode || fmtMsRange(startMs, endMs),
        text,
        role: '',
        reason: hasComp ? `违规句（${c.compliance_hits[0]}）` : '',
      };
      if (hasComp) {
        dropped.push(entry);
      } else if (text) {
        clips.push(entry);
        if (endMs > startMs) estimatedMs += endMs - startMs;
      }
    });
    return {
      summary: '',
      clips,
      dropped,
      estimated_duration_ms: estimatedMs,
      reordered_script: clips.map((c) => c.text).join('\n'),
      is_legacy_fallback: true,
    };
  }

  function ensureRebuildState(item, forceReset = false) {
    const plan = getEffectiveRebuildPlan(item);
    if (!plan) return null;
    const planSig = JSON.stringify([item.updated_at || '', plan.clips || [], plan.dropped || []]);
    const existing = state.rebuildDrafts[item.id];
    if (!forceReset && existing && existing.planSig === planSig) {
      return existing;
    }
    const defaultName = `${stripExt(baseName(item.video_path) || item.file_name)}-AI重构`;
    const next = {
      planSig,
      clips: (plan.clips || []).map((c) => ({ ...c })),
      dropped: (plan.dropped || []).map((d) => ({ ...d })),
      draftName: existing?.draftName && !forceReset ? existing.draftName : defaultName,
      dirty: false,
    };
    state.rebuildDrafts[item.id] = next;
    return next;
  }

  function computeRebuildPreview(rbState, plan) {
    const clips = rbState?.clips || [];
    let ms = 0;
    clips.forEach((c) => {
      const dur = Number(c.end_ms || 0) - Number(c.start_ms || 0);
      if (dur > 0) ms += dur;
    });
    if (!ms && !rbState?.dirty && plan?.estimated_duration_ms) {
      ms = Number(plan.estimated_duration_ms || 0);
    }
    const script = clips.length
      ? clips.map((c) => String(c.text || '').trim()).filter(Boolean).join('\n')
      : (rbState?.dirty ? '' : String(plan?.reordered_script || ''));
    return { durationMs: ms, script };
  }

  function renderRebuildSectionHtml(item) {
    const plan = getEffectiveRebuildPlan(item);
    if (!plan) return '';
    const rb = ensureRebuildState(item);
    if (!rb) return '';
    const { durationMs, script } = computeRebuildPreview(rb, plan);
    const hasVideo = Boolean(item.video_path);
    const videoName = baseName(item.video_path);
    const rebuilt = item.rebuilt_draft || null;

    const clipsHtml = rb.clips.length
      ? rb.clips.map((c, idx) => {
          const tc = c.timecode || fmtMsRange(c.start_ms, c.end_ms);
          const tcHtml = tc
            ? (hasVideo
                ? `<button type="button" class="rv-tc-btn" data-rv-seek="${Number(c.start_ms || 0)}" title="点击跳转视频播放">${esc(tc)}</button>`
                : `<span class="rv-tc-static">${esc(tc)}</span>`)
            : '';
          return `<div class="rv-clip-row">
            <span class="rv-clip-idx">${idx + 1}</span>
            <div class="rv-clip-body">
              <div class="rv-clip-meta">
                ${tcHtml}
                ${c.role ? `<span class="rv-cat-tag">${esc(c.role)}</span>` : ''}
                ${c.reason ? `<span class="rv-clip-reason">${esc(c.reason)}</span>` : ''}
              </div>
              <p class="rv-clip-text">${esc(c.text || '')}</p>
            </div>
            <div class="rv-clip-ops">
              <button type="button" class="rv-icon-btn" data-rv-clip-up="${idx}" ${idx === 0 ? 'disabled' : ''} title="上移">↑</button>
              <button type="button" class="rv-icon-btn" data-rv-clip-down="${idx}" ${idx === rb.clips.length - 1 ? 'disabled' : ''} title="下移">↓</button>
              <button type="button" class="rv-icon-btn is-danger" data-rv-clip-remove="${idx}" title="移除">✕</button>
            </div>
          </div>`;
        }).join('')
      : '<div class="rv-clip-empty">当前时间线为空，可从下方「建议删除」中捞回句子，或点击「恢复 AI 推荐顺序」。</div>';

    const droppedHtml = rb.dropped.length
      ? `<details class="rv-dropped-box">
          <summary>建议删除的句子（${rb.dropped.length} 句 · 点击展开可捞回）</summary>
          <div class="rv-dropped-list">
            ${rb.dropped.map((d, dIdx) => {
              const tc = d.timecode || fmtMsRange(d.start_ms, d.end_ms);
              return `<div class="rv-dropped-row">
                <div class="rv-dropped-body">
                  <div class="rv-clip-meta">
                    ${tc ? `<span class="rv-tc-static">${esc(tc)}</span>` : ''}
                    ${d.reason ? `<span class="rv-flag-long">${esc(d.reason)}</span>` : ''}
                  </div>
                  <p class="rv-clip-text">${esc(d.text || '')}</p>
                </div>
                <button type="button" class="button ghost small" data-rv-clip-restore="${dIdx}">捞回加入时间线</button>
              </div>`;
            }).join('')}
          </div>
        </details>`
      : '';

    const receiptHtml = rebuilt
      ? `<div class="rv-rebuild-receipt">
          <b>已生成剪映重构草稿：${esc(rebuilt.draft_name || '')}</b>
          <div class="rv-receipt-meta">
            ${rebuilt.clip_count != null ? `<span>片段数：${rebuilt.clip_count} 段</span>` : ''}
            ${rebuilt.duration_ms ? `<span>预估时长：${fmtDur(rebuilt.duration_ms / 1000)}</span>` : ''}
          </div>
          ${rebuilt.draft_dir ? `<code class="rv-receipt-path">${esc(rebuilt.draft_dir)}</code>` : ''}
          <small>打开剪映刷新草稿箱即可继续精修。</small>
        </div>`
      : '';

    const legacyNoticeHtml = plan.is_legacy_fallback
      ? `<div class="rv-legacy-notice" style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px;margin:8px 0 12px;border-radius:8px;background:rgba(245,158,11,0.12);border:1px solid rgba(245,158,11,0.32);font-size:13px;">
          <span>当前为升级前历史记录，已按原顺序自动剔除违规句生成默认时间线；如需 AI 智能重排顺序，点击右上角『重审』即可</span>
          <button type="button" class="button ghost small" data-rv-retry="${esc(item.id)}">重审获取 AI 重排</button>
        </div>`
      : '';

    return `<section class="rv-section rv-rebuild-card" id="rvRebuildSection">
      <div class="rv-section-head">
        <h3>AI 重排后台词 &amp; 新建时间线（人工确认后写入剪映）</h3>
        <div class="rv-rebuild-head-ops">
          <span class="rv-rebuild-stat">共 ${rb.clips.length} 段 · 预估新片长 ${durationMs ? fmtDur(durationMs / 1000) : '—'}</span>
          <button type="button" class="button ghost small" id="rvResetRebuild">恢复 AI 推荐顺序</button>
        </div>
      </div>
      ${legacyNoticeHtml}
      ${plan.summary ? `<p class="rv-rebuild-summary">${esc(plan.summary)}</p>` : ''}
      <div class="rv-script-preview">
        <div class="rv-script-preview-head">
          <span>重排后完整台词预览（随下方时间线实时更新）</span>
          <button type="button" class="button ghost small" id="rvCopyReorderedScript">一键复制重排台词</button>
        </div>
        <pre class="rv-script-body">${esc(script || '暂无可拼接台词')}</pre>
      </div>
      <div class="rv-clip-list">${clipsHtml}</div>
      ${droppedHtml}
      <div class="rv-rebuild-footer">
        <div class="rv-bind-row">
          <div class="rv-bind-info">
            <span class="rv-bind-label">关联成品 MP4：</span>
            ${hasVideo
              ? `<b class="rv-bind-name" title="${esc(item.video_path)}">${esc(videoName)}</b>`
              : '<span class="rv-bind-missing">尚未关联成品 MP4（生成剪映草稿前需先绑定）</span>'}
          </div>
          <button type="button" class="button ghost small" id="rvBindVideo">${hasVideo ? '更换 MP4' : '绑定对应 MP4'}</button>
        </div>
        <div class="rv-draft-submit-row">
          <label class="rv-draft-name-field">
            <span>新草稿名</span>
            <input type="text" id="rvDraftName" value="${esc(rb.draftName)}" placeholder="输入剪映重构草稿名称">
          </label>
          <button type="button" class="button primary" id="rvRebuildDraft" ${!rb.clips.length ? 'disabled' : ''}>人工确认 · 一键生成剪映重构草稿</button>
        </div>
        ${receiptHtml}
      </div>
    </section>`;
  }

  function refreshRebuildSection() {
    const item = state.detail;
    const sec = $('#rvRebuildSection', root);
    if (!item || !sec) return;
    const html = renderRebuildSectionHtml(item);
    if (!html) return;
    const tpl = document.createElement('template');
    tpl.innerHTML = html.trim();
    sec.replaceWith(tpl.content.firstElementChild);
  }

  function fmtTime(iso) {
    if (!iso) return '—';
    try {
      return new Intl.DateTimeFormat('zh-CN', {
        month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
      }).format(new Date(iso));
    } catch {
      return iso;
    }
  }

  function badgeHtml(item) {
    if (item.status === 'done' && item.verdict && VERDICT_META[item.verdict]) {
      const m = VERDICT_META[item.verdict];
      return `<span class="rv-badge rv-badge-${m.cls}">${m.label}</span>`;
    }
    const s = STATUS_META[item.status] || { label: item.status || '未知', cls: 'running' };
    return `<span class="rv-badge rv-badge-${s.cls}">${s.label}</span>`;
  }

  function seekVideo(ms) {
    const video = $('#rvVideoPlayer', root);
    if (!video) return showToast('当前没有可播放的视频');
    const sec = Math.max(0, Number(ms || 0) / 1000);
    try {
      video.currentTime = sec;
      video.play().catch(() => {});
      video.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch {
      showToast('视频尚未加载完成，请稍后重试');
    }
  }

  function buildCopyChecklist(item) {
    const res = item.result || {};
    const vm = VERDICT_META[res.verdict] || { label: '待复核' };
    const lines = [
      `【成品终审修改清单】${item.file_name}`,
      `结论：${vm.label}（总分 ${res.overall_score ?? '-'}）`,
      `总评：${res.one_line_summary || ''}`,
      '',
    ];
    const actions = res.action_items || [];
    if (actions.length) {
      lines.push('修改项（按时间轴）：');
      actions.forEach((a, idx) => {
        const sm = SEV_META[a.severity]?.label || a.severity;
        lines.push(`${idx + 1}. [${a.timecode}] [${sm}/${a.category}] ${a.issue}`);
        if (a.quote) lines.push(`   原话：${a.quote}`);
        lines.push(`   建议：${a.suggestion}`);
      });
    } else {
      lines.push('修改项：无必改问题，可直接发布。');
    }
    const cand = res.hook_analysis?.better_hook_candidate;
    if (cand && (cand.timecode || cand.quote)) {
      lines.push('', `更强钩子候选：[${cand.timecode}] ${cand.quote}（${cand.reason || ''}）`);
    }
    if (res.reorder_suggestion && res.reorder_suggestion !== '当前顺序顺畅') {
      lines.push(`重排建议：${res.reorder_suggestion}`);
    }
    return lines.join('\n');
  }

  function renderModelSelect() {
    const sel = $('#rvModelSelect', root);
    if (!sel) return;
    const cfg = state.config || {};
    const curProvider = String(cfg.review_ai_provider || '').trim().toLowerCase();
    const curModel = String(cfg.review_ai_model || '').trim();
    const currentVal = (curProvider || curModel) ? `${curProvider}::${curModel}` : '';

    const opts = Array.isArray(state.models?.options) && state.models.options.length
      ? state.models.options
      : [{ provider: '', model: '', label: `跟随系统设置（${state.models?.default_label || '默认'}）`, group: '默认' }];

    const groups = new Map();
    let hasCurrent = currentVal === '';
    opts.forEach((opt) => {
      const p = String(opt.provider || '').trim().toLowerCase();
      const m = String(opt.model || '').trim();
      const val = (p || m) ? `${p}::${m}` : '';
      if (val === currentVal) hasCurrent = true;
      const grp = opt.group || '其他';
      if (!groups.has(grp)) groups.set(grp, []);
      groups.get(grp).push({ val, label: opt.label || (val ? `${p} / ${m}` : '跟随系统设置') });
    });

    if (!hasCurrent && currentVal) {
      if (!groups.has('当前已选')) groups.set('当前已选', []);
      groups.get('当前已选').push({ val: currentVal, label: `${curProvider} / ${curModel}` });
    }

    const htmlParts = [];
    groups.forEach((items, grp) => {
      if (grp === '默认') {
        items.forEach((it) => {
          htmlParts.push(`<option value="${esc(it.val)}">${esc(it.label)}</option>`);
        });
      } else {
        htmlParts.push(`<optgroup label="${esc(grp)}">${items.map((it) => `<option value="${esc(it.val)}">${esc(it.label)}</option>`).join('')}</optgroup>`);
      }
    });

    const nextHtml = htmlParts.join('');
    if (sel.dataset.renderedHtml !== nextHtml) {
      sel.innerHTML = nextHtml;
      sel.dataset.renderedHtml = nextHtml;
    }
    if (document.activeElement !== sel) {
      sel.value = currentVal;
    }
  }

  function renderWatcherBar() {
    const cfg = state.config || {};
    const w = state.watcher || {};
    const dirInput = $('#rvWatchDir', root);
    if (dirInput && document.activeElement !== dirInput) {
      dirInput.value = cfg.watch_dir || '';
    }
    const chkEnabled = $('#rvWatchEnabled', root);
    if (chkEnabled) chkEnabled.checked = Boolean(cfg.watch_enabled);
    const chkOnlyNew = $('#rvWatchOnlyNew', root);
    if (chkOnlyNew) chkOnlyNew.checked = Boolean(cfg.watch_only_new);
    const chkComp = $('#rvEnableCompliance', root);
    if (chkComp) chkComp.checked = Boolean(cfg.enable_compliance);
    const chkAsr = $('#rvAllowAsrFallback', root);
    if (chkAsr) chkAsr.checked = Boolean(cfg.allow_asr_fallback);
    renderModelSelect();

    const indicator = $('#rvWatcherIndicator', root);
    if (!indicator) return;
    let dotCls = 'idle';
    let text = '未启用自动监听';
    if (cfg.watch_enabled) {
      if (w.last_error) {
        dotCls = 'error';
        text = `监听异常：${w.last_error}`;
      } else if (w.running) {
        dotCls = 'live';
        const extra = [];
        if (w.stabilizing_count > 0) extra.push(`稳态确认中 ${w.stabilizing_count} 个`);
        if (state.queueLength > 0) extra.push(`排队 ${state.queueLength} 个`);
        text = `监听中${extra.length ? ' · ' + extra.join(' · ') : ''}`;
      } else {
        dotCls = 'warn';
        text = cfg.watch_dir ? '等待监听启动' : '请先选择监听目录';
      }
    }
    indicator.innerHTML = `<span class="rv-dot rv-dot-${dotCls}"></span><span>${esc(text)}</span>`;
  }

  function renderList() {
    const tabsEl = $('#rvFilterTabs', root);
    const listEl = $('#rvQueueList', root);
    if (!tabsEl || !listEl) return;

    const c = state.counts || {};
    const tabs = [
      ['all', '全部', c.all || 0],
      ['rework', '建议返工', c.rework || 0],
      ['minor_fix', '微调后发', c.minor_fix || 0],
      ['pass', '通过', c.pass || 0],
    ];
    tabsEl.innerHTML = tabs.map(([id, label, count]) => `
      <button type="button" class="tab-button ${state.filter === id ? 'active' : ''}" data-rv-filter="${id}">
        ${label}<span class="rv-tab-count">${count}</span>
      </button>
    `).join('');

    const filtered = state.items.filter((item) => {
      if (state.filter === 'all') return true;
      return item.status === 'done' && item.verdict === state.filter;
    });

    const sig = JSON.stringify([state.filter, state.selectedId, filtered]);
    if (state.listSignature === sig) return;
    state.listSignature = sig;

    if (!filtered.length) {
      listEl.innerHTML = `<div class="empty rv-empty">
        <h3>${state.items.length ? '当前筛选下无记录' : '还没有终审记录'}</h3>
        <p>${state.items.length ? '切换上方状态筛选查看其他终审结果。' : '点击右上角选择成品 MP4，或启用自动监听剪映导出目录。'}</p>
      </div>`;
      return;
    }

    listEl.innerHTML = filtered.map((item) => {
      const selected = item.id === state.selectedId;
      const srcLabel = SOURCE_LABELS[item.source] || '手动';
      const tsBadge = transcriptSourceBadgeHtml(item);
      const modelBadge = modelBadgeHtml(item);
      const rebuiltBadge = item.rebuilt_draft ? '<span class="rv-rebuilt-pill">已重构草稿</span>' : '';
      const scoreHtml = item.overall_score != null ? `<span class="rv-score-pill">${item.overall_score}分</span>` : '';
      const compHtml = item.compliance_count > 0 ? `<span class="rv-comp-pill">违规 ${item.compliance_count}</span>` : '';
      return `<article class="rv-item ${selected ? 'active' : ''}" data-rv-select="${esc(item.id)}">
        <div class="rv-item-top">
          <b class="rv-item-name" title="${esc(item.file_name)}">${esc(item.file_name)}</b>
          ${badgeHtml(item)}
        </div>
        <div class="rv-item-meta">
          <span class="rv-src-tag rv-src-${esc(item.source)}">${esc(srcLabel)}</span>
          ${tsBadge}
          ${modelBadge}
          ${rebuiltBadge}
          ${scoreHtml}
          ${compHtml}
          <span>${item.duration_sec ? fmtDur(item.duration_sec) : '—'}</span>
          <span>${fmtTime(item.created_at)}</span>
        </div>
        ${item.one_line_summary ? `<p class="rv-item-summary">${esc(item.one_line_summary)}</p>` : ''}
        ${item.status === 'failed' && item.error ? `<p class="rv-item-error">${esc(item.error)}</p>` : ''}
        <div class="rv-item-actions">
          <button type="button" class="link-button" data-rv-retry="${esc(item.id)}">重审</button>
          <button type="button" class="link-button text-danger" data-rv-delete="${esc(item.id)}">删除</button>
        </div>
      </article>`;
    }).join('');
  }

  function renderDetail(item) {
    const box = $('#rvDetailPanel', root);
    if (!box) return;

    if (!item) {
      state.detailSignature = 'empty';
      box.innerHTML = `<div class="empty rv-empty-detail">
        <h3>选择左侧终审记录查看报告</h3>
        <p>提交剪映导出成品 MP4 后，系统会自动转写、执行抖音严格合规扫雷，并输出按时间轴定位的修改清单。</p>
      </div>`;
      return;
    }

    const sig = JSON.stringify([
      item.id,
      item.status,
      item.updated_at,
      item.error,
      item.video_path,
      item.rebuilt_draft,
      item.result,
    ]);
    const videoEl = $('#rvVideoPlayer', root);
    const isPlayingSameVideo = Boolean(
      videoEl && videoEl.dataset.itemId === item.id && !videoEl.paused
    );
    if (state.detailSignature === sig) return;
    if (isPlayingSameVideo && item.status === 'done') return;
    state.detailSignature = sig;

    const isRunning = ['stabilizing', 'transcribing', 'reviewing'].includes(item.status);
    const res = item.result || null;
    const dims = res?.dimension_scores || {};
    const actions = res?.action_items || [];
    const hook = res?.hook_analysis || {};
    const cand = hook.better_hook_candidate;
    const clauses = item.clauses || [];

    const headerActions = `
      <div class="rv-detail-btns">
        ${res ? '<button type="button" class="button ghost small" id="rvCopyChecklist">一键复制修改清单</button>' : ''}
        <button type="button" class="button ghost small" data-rv-open-folder="${esc(item.id)}">打开文件位置</button>
        <button type="button" class="button ghost small" data-rv-retry="${esc(item.id)}">重审</button>
      </div>
    `;

    let bodyHtml = '';
    if (isRunning) {
      const stageText = STATUS_META[item.status]?.label || '处理中';
      bodyHtml = `<div class="rv-progress-card">
        <div class="spinner"></div>
        <div>
          <h3>${esc(stageText)}…</h3>
          <p>正在依次执行语音转写、抖音严格合规扫雷与 AI 终审评分，页面会自动刷新。</p>
        </div>
      </div>`;
    } else if (item.status === 'failed') {
      bodyHtml = `<div class="danger-box">
        <b>终审失败</b>
        <p>${esc(item.error || '未知错误')}</p>
      </div>`;
    } else if (res) {
      const dimsHtml = DIM_META.map(([key, title]) => {
        const d = dims[key] || { score: 0, comment: '—' };
        const score = Number(d.score || 0);
        const level = score >= 82 ? 'high' : score >= 65 ? 'mid' : 'low';
        return `<div class="rv-dim-card">
          <div class="rv-dim-head"><span>${title}</span><strong class="rv-score-${level}">${score}</strong></div>
          <div class="rv-dim-bar"><i class="rv-bar-${level}" style="width:${Math.max(0, Math.min(100, score))}%"></i></div>
          <p>${esc(d.comment || '')}</p>
        </div>`;
      }).join('');

      const actionsHtml = actions.length
        ? actions.map((a) => {
            const sm = SEV_META[a.severity] || SEV_META.warning;
            return `<div class="rv-action-row rv-sev-${sm.cls}">
              <div class="rv-action-head">
                <span class="rv-sev-tag rv-sev-tag-${sm.cls}">${sm.label}</span>
                <span class="rv-cat-tag">${esc(a.category || '话术')}</span>
                <button type="button" class="rv-tc-btn" data-rv-seek="${Number(a.start_ms || 0)}" title="点击跳转视频播放">${esc(a.timecode || '00:00-00:00')}</button>
                <b class="rv-action-issue">${esc(a.issue || '')}</b>
              </div>
              ${a.quote ? `<blockquote class="rv-quote">「${esc(a.quote)}」</blockquote>` : ''}
              <p class="rv-suggestion"><b>修改建议：</b>${esc(a.suggestion || '')}</p>
            </div>`;
          }).join('')
        : '<div class="rv-pass-note">未发现必改问题，节奏与合规均达标，可直接发布。</div>';

      const hookHtml = `<div class="rv-hook-grid">
        <div class="rv-subcard">
          <h4>前 3 秒钩子诊断</h4>
          <p>${esc(hook.current_hook_comment || '—')}</p>
          ${cand && (cand.timecode || cand.quote) ? `
            <div class="rv-better-hook">
              <div class="rv-better-hook-top">
                <span class="rv-cat-tag">更强钩子候选</span>
                ${cand.timecode ? `<button type="button" class="rv-tc-btn" data-rv-seek="${Number(cand.start_ms || 0)}">${esc(cand.timecode)}</button>` : ''}
              </div>
              ${cand.quote ? `<blockquote class="rv-quote">「${esc(cand.quote)}」</blockquote>` : ''}
              ${cand.reason ? `<small>${esc(cand.reason)}</small>` : ''}
            </div>
          ` : ''}
        </div>
        <div class="rv-subcard">
          <h4>段落重排建议</h4>
          <p>${esc(res.reorder_suggestion || '当前顺序顺畅')}</p>
        </div>
      </div>`;

      bodyHtml = `
        <div class="rv-dim-grid">${dimsHtml}</div>
        ${renderRebuildSectionHtml(item)}
        <div class="rv-section">
          <div class="rv-section-head"><h3>可执行修改清单</h3><span>共 ${actions.length} 项 · 点击时间戳定位播放</span></div>
          <div class="rv-action-list">${actionsHtml}</div>
        </div>
        ${hookHtml}
      `;
    }

    const transcriptHtml = clauses.length ? `
      <details class="rv-transcript">
        <summary>查看完整带时间戳逐句台词（${clauses.length} 句）</summary>
        <div class="rv-clause-list">
          ${clauses.map((c) => {
            const hasComp = Array.isArray(c.compliance_hits) && c.compliance_hits.length > 0;
            return `<div class="rv-clause-row ${hasComp ? 'is-compliance' : ''} ${c.is_long ? 'is-long' : ''}">
              <button type="button" class="rv-tc-btn" data-rv-seek="${Number(c.start_ms || 0)}">${esc(c.timecode || '')}</button>
              <span class="rv-clause-text">${esc(c.text || '')}</span>
              <span class="rv-clause-flags">
                ${c.is_long ? `<em class="rv-flag-long">超长 ${Number(c.duration_sec || 0).toFixed(1)}s</em>` : ''}
                ${hasComp ? `<em class="rv-flag-comp">${esc(c.compliance_hits[0])}</em>` : ''}
              </span>
            </div>`;
          }).join('')}
        </div>
      </details>
    ` : '';

    const hasVideo = Boolean(item.video_path || (!item.subtitle_path && item.file_path));
    const tsBadge = transcriptSourceBadgeHtml(item);
    const modelBadge = modelBadgeHtml(item);
    const rebuiltBadge = item.rebuilt_draft ? '<span class="rv-rebuilt-pill">已重构草稿</span>' : '';

    box.innerHTML = `
      <div class="rv-detail-head">
        <div class="rv-detail-title">
          <div class="rv-detail-badges">
            ${badgeHtml(item)}
            ${res ? `<span class="rv-overall-score"><b>${res.overall_score ?? '-'}</b><small>/ 100</small></span>` : ''}
            ${res?.degraded ? '<span class="rv-cat-tag">规则兜底模式</span>' : ''}
            <span class="rv-src-tag rv-src-${esc(item.source)}">${esc(SOURCE_LABELS[item.source] || '手动')}</span>
            ${tsBadge}
            ${modelBadge}
            ${rebuiltBadge}
          </div>
          <h2 title="${esc(item.file_path)}">${esc(item.file_name)}</h2>
          <p class="rv-one-line">${esc(res?.one_line_summary || item.file_path)}</p>
        </div>
        ${headerActions}
      </div>
      <div class="rv-player-wrap ${hasVideo ? '' : 'is-subtitle-only'}">
        ${hasVideo ? `<video id="rvVideoPlayer" data-item-id="${esc(item.id)}" controls preload="metadata" src="/api/review/video/${encodeURIComponent(item.id)}"></video>` : ''}
        <div class="rv-player-meta">
          <span>时长：${item.duration_sec ? fmtDur(item.duration_sec) : '—'}</span>
          <span>子句：${item.clause_count || clauses.length || 0} 句</span>
          <span>合规扫雷：${item.enable_compliance ? '已开启' : '未开启'}</span>
          <span>命中违规：${(item.compliance_hits || []).length} 处</span>
          ${item.has_timestamps === false ? '<span>时间戳：无（纯文本）</span>' : ''}
        </div>
      </div>
      ${bodyHtml}
      ${transcriptHtml}
    `;
  }

  async function loadDetail(id) {
    if (!id) {
      state.detail = null;
      renderDetail(null);
      return;
    }
    try {
      const detail = await req(`/api/review/detail/${encodeURIComponent(id)}`);
      if (!mounted || state.selectedId !== id) return;
      state.detail = detail;
      renderDetail(detail);
    } catch (err) {
      if (!mounted) return;
      showToast(err.message);
    }
  }

  async function refreshAll() {
    if (!mounted) return;
    try {
      const [statusData, listData, modelsData] = await Promise.all([
        req('/api/review/status'),
        req('/api/review/list'),
        req('/api/review/models').catch(() => null),
      ]);
      if (!mounted) return;
      state.config = statusData.config || state.config;
      if (modelsData && Array.isArray(modelsData.options)) {
        state.models = modelsData;
      }
      state.watcher = statusData.watcher || null;
      state.queueLength = Number(statusData.queue_length || 0);
      state.items = listData.items || [];
      state.counts = listData.counts || state.counts;

      if (!state.selectedId || !state.items.some((i) => i.id === state.selectedId)) {
        state.selectedId = state.items[0]?.id || null;
      }

      renderWatcherBar();
      renderList();

      if (state.selectedId) {
        await loadDetail(state.selectedId);
      } else {
        renderDetail(null);
      }
    } catch (err) {
      showToast(err.message);
    }
    schedulePoll();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!mounted) return;
    const hasActive = state.items.some((i) => ['stabilizing', 'transcribing', 'reviewing'].includes(i.status));
    const watchOn = Boolean(state.config?.watch_enabled);
    if (hasActive || watchOn) {
      pollTimer = setTimeout(refreshAll, hasActive ? 2500 : 5000);
    }
  }

  async function saveConfig(patch) {
    const updated = await req('/api/review/config', {
      method: 'POST',
      body: JSON.stringify(patch),
    });
    state.config = {
      watch_enabled: updated.watch_enabled,
      watch_dir: updated.watch_dir,
      watch_only_new: updated.watch_only_new,
      enable_compliance: updated.enable_compliance,
      allow_asr_fallback: Boolean(updated.allow_asr_fallback),
      poll_interval_sec: updated.poll_interval_sec,
      review_ai_provider: updated.review_ai_provider || '',
      review_ai_model: updated.review_ai_model || '',
    };
    if (updated.available_models && Array.isArray(updated.available_models.options)) {
      state.models = updated.available_models;
    }
    state.watcher = updated.watcher || state.watcher;
    renderWatcherBar();
    schedulePoll();
    return updated;
  }

  async function pickPath(kind) {
    const res = await req('/api/files/pick', {
      method: 'POST',
      body: JSON.stringify({ kind }),
    });
    return res.cancelled ? '' : (res.path || '');
  }

  function bindEvents(pageRoot) {
    pageRoot.addEventListener('click', async (e) => {
      const seekBtn = e.target.closest('[data-rv-seek]');
      if (seekBtn) {
        seekVideo(seekBtn.dataset.rvSeek);
        return;
      }

      const filterBtn = e.target.closest('[data-rv-filter]');
      if (filterBtn) {
        state.filter = filterBtn.dataset.rvFilter;
        state.listSignature = '';
        renderList();
        return;
      }

      const retryBtn = e.target.closest('[data-rv-retry]');
      if (retryBtn) {
        e.stopPropagation();
        const id = retryBtn.dataset.rvRetry;
        retryBtn.disabled = true;
        try {
          await req(`/api/review/retry/${encodeURIComponent(id)}`, {
            method: 'POST',
            body: JSON.stringify({ enable_compliance: Boolean(state.config.enable_compliance) }),
          });
          showToast('已重新加入终审队列');
          state.selectedId = id;
          state.detailSignature = '';
          await refreshAll();
        } catch (err) {
          showToast(err.message);
        } finally {
          retryBtn.disabled = false;
        }
        return;
      }

      const delBtn = e.target.closest('[data-rv-delete]');
      if (delBtn) {
        e.stopPropagation();
        const id = delBtn.dataset.rvDelete;
        if (!confirm('确定删除该终审记录吗？（不会删除本地视频文件）')) return;
        try {
          await req(`/api/review/item/${encodeURIComponent(id)}`, { method: 'DELETE' });
          if (state.selectedId === id) {
            state.selectedId = null;
            state.detail = null;
            state.detailSignature = '';
          }
          showToast('终审记录已删除');
          await refreshAll();
        } catch (err) {
          showToast(err.message);
        }
        return;
      }

      const openFolderBtn = e.target.closest('[data-rv-open-folder]');
      if (openFolderBtn) {
        const id = openFolderBtn.dataset.rvOpenFolder;
        try {
          await req(`/api/review/open-folder/${encodeURIComponent(id)}`, { method: 'POST', body: '{}' });
          showToast('已在资源管理器中定位文件');
        } catch (err) {
          showToast(err.message);
        }
        return;
      }

      if (e.target.closest('#rvCopyChecklist')) {
        if (!state.detail) return;
        await copyText(buildCopyChecklist(state.detail), '修改清单已复制到剪贴板');
        return;
      }

      if (e.target.closest('#rvCopyReorderedScript')) {
        const item = state.detail;
        const plan = getEffectiveRebuildPlan(item);
        if (!item || !plan) return;
        const rb = ensureRebuildState(item);
        const { script } = computeRebuildPreview(rb, plan);
        if (!script) return showToast('当前没有可复制的重排台词');
        await copyText(script, '重排后完整台词已复制到剪贴板');
        return;
      }

      if (e.target.closest('#rvResetRebuild')) {
        if (!state.detail) return;
        ensureRebuildState(state.detail, true);
        refreshRebuildSection();
        showToast('已恢复 AI 推荐顺序');
        return;
      }

      const upBtn = e.target.closest('[data-rv-clip-up]');
      if (upBtn && state.detail) {
        const idx = Number(upBtn.dataset.rvClipUp);
        const rb = ensureRebuildState(state.detail);
        if (rb && idx > 0 && idx < rb.clips.length) {
          const [moved] = rb.clips.splice(idx, 1);
          rb.clips.splice(idx - 1, 0, moved);
          rb.dirty = true;
          refreshRebuildSection();
        }
        return;
      }

      const downBtn = e.target.closest('[data-rv-clip-down]');
      if (downBtn && state.detail) {
        const idx = Number(downBtn.dataset.rvClipDown);
        const rb = ensureRebuildState(state.detail);
        if (rb && idx >= 0 && idx < rb.clips.length - 1) {
          const [moved] = rb.clips.splice(idx, 1);
          rb.clips.splice(idx + 1, 0, moved);
          rb.dirty = true;
          refreshRebuildSection();
        }
        return;
      }

      const remBtn = e.target.closest('[data-rv-clip-remove]');
      if (remBtn && state.detail) {
        const idx = Number(remBtn.dataset.rvClipRemove);
        const rb = ensureRebuildState(state.detail);
        if (rb && idx >= 0 && idx < rb.clips.length) {
          const [removed] = rb.clips.splice(idx, 1);
          rb.dropped.unshift({ ...removed, reason: removed.reason || '人工移除' });
          rb.dirty = true;
          refreshRebuildSection();
        }
        return;
      }

      const restoreBtn = e.target.closest('[data-rv-clip-restore]');
      if (restoreBtn && state.detail) {
        const dIdx = Number(restoreBtn.dataset.rvClipRestore);
        const rb = ensureRebuildState(state.detail);
        if (rb && dIdx >= 0 && dIdx < rb.dropped.length) {
          const [restored] = rb.dropped.splice(dIdx, 1);
          rb.clips.push({ ...restored });
          rb.dirty = true;
          refreshRebuildSection();
        }
        return;
      }

      const bindVideoBtn = e.target.closest('#rvBindVideo');
      if (bindVideoBtn && state.detail) {
        const item = state.detail;
        bindVideoBtn.disabled = true;
        try {
          const videoPath = await pickPath('video');
          if (!videoPath) return;
          await req(`/api/review/bind-video/${encodeURIComponent(item.id)}`, {
            method: 'POST',
            body: JSON.stringify({ video_path: videoPath }),
          });
          showToast('已绑定对应成品 MP4');
          state.detailSignature = '';
          await refreshAll();
        } catch (err) {
          showToast(err.message);
        } finally {
          bindVideoBtn.disabled = false;
        }
        return;
      }

      const rebuildBtn = e.target.closest('#rvRebuildDraft');
      if (rebuildBtn && state.detail) {
        const item = state.detail;
        const rb = ensureRebuildState(item);
        if (!rb || !rb.clips.length) return showToast('请至少保留 1 段台词再生成草稿');
        if (!item.video_path) return showToast('请先点击「绑定对应 MP4」关联成品视频');
        const nameInput = $('#rvDraftName', root);
        const draftName = (nameInput?.value || rb.draftName || '').trim();
        rb.draftName = draftName;
        rebuildBtn.disabled = true;
        try {
          const res = await req(`/api/review/rebuild-draft/${encodeURIComponent(item.id)}`, {
            method: 'POST',
            body: JSON.stringify({
              clips: rb.clips,
              video_path: item.video_path,
              draft_name: draftName,
            }),
          });
          showToast(`已生成剪映重构草稿：${res.draft_name || draftName}`);
          state.detailSignature = '';
          await refreshAll();
        } catch (err) {
          showToast(err.message);
        } finally {
          rebuildBtn.disabled = false;
        }
        return;
      }

      const itemCard = e.target.closest('[data-rv-select]');
      if (itemCard) {
        const id = itemCard.dataset.rvSelect;
        if (state.selectedId !== id) {
          state.selectedId = id;
          state.listSignature = '';
          state.detailSignature = '';
          renderList();
          await loadDetail(id);
        }
      }
    });

    pageRoot.addEventListener('input', (e) => {
      if (e.target && e.target.id === 'rvDraftName' && state.detail) {
        const rb = ensureRebuildState(state.detail);
        if (rb) rb.draftName = e.target.value;
      }
    });

    $('#rvPickSubtitle', root)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const subtitlePath = await pickPath('subtitle');
        if (!subtitlePath) return;
        const res = await req('/api/review/submit', {
          method: 'POST',
          body: JSON.stringify({
            subtitle_path: subtitlePath,
            source: 'manual',
            enable_compliance: Boolean(state.config.enable_compliance),
          }),
        });
        const created = res.submitted?.[0];
        if (created) {
          state.selectedId = created.id;
          showToast(`已加入终审队列（直读字幕）：${created.file_name}`);
        } else if (res.skipped?.length) {
          state.selectedId = res.skipped[0].existing_id || state.selectedId;
          showToast('该字幕已终审，已定位到历史报告');
        }
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $('#rvPickVideo', root)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const path = await pickPath('video');
        if (!path) return;
        const res = await req('/api/review/submit', {
          method: 'POST',
          body: JSON.stringify({
            path,
            source: 'manual',
            enable_compliance: Boolean(state.config.enable_compliance),
          }),
        });
        const created = res.submitted?.[0];
        if (created) {
          state.selectedId = created.id;
          showToast(`已加入终审队列：${created.file_name}`);
        } else if (res.skipped?.length) {
          state.selectedId = res.skipped[0].existing_id || state.selectedId;
          showToast('该版本成品已终审，已定位到历史报告');
        }
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $('#rvPickBatchFolder', root)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const folder = await pickPath('dir');
        if (!folder) return;
        const res = await req('/api/review/scan-folder', {
          method: 'POST',
          body: JSON.stringify({
            folder,
            auto_enqueue: true,
            enable_compliance: Boolean(state.config.enable_compliance),
          }),
        });
        const n = res.enqueued?.length || 0;
        showToast(n ? `已批量入队 ${n} 条成品视频` : `目录共 ${res.total || 0} 条视频，均已终审过`);
        if (n) state.selectedId = res.enqueued[0].id;
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $('#rvPickWatchDir', root)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const folder = await pickPath('dir');
        if (!folder) return;
        $('#rvWatchDir', root).value = folder;
        await saveConfig({ watch_dir: folder });
        showToast('监听目录已更新');
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $('#rvWatchDir', root)?.addEventListener('change', async (e) => {
      try {
        await saveConfig({ watch_dir: e.target.value.trim() });
        showToast('监听目录已保存');
      } catch (err) {
        showToast(err.message);
      }
    });

    $('#rvWatchEnabled', root)?.addEventListener('change', async (e) => {
      const enabled = e.target.checked;
      const dir = $('#rvWatchDir', root).value.trim();
      if (enabled && !dir) {
        e.target.checked = false;
        showToast('请先选择监听目录');
        return;
      }
      try {
        await saveConfig({ watch_enabled: enabled, watch_dir: dir });
        showToast(enabled ? '已开启自动监听导出目录' : '已关闭自动监听');
      } catch (err) {
        e.target.checked = !enabled;
        showToast(err.message);
      }
    });

    $('#rvWatchOnlyNew', root)?.addEventListener('change', async (e) => {
      try {
        await saveConfig({ watch_only_new: e.target.checked });
        showToast(e.target.checked ? '已切换为仅监听新增文件' : '将检测目录中未终审文件');
      } catch (err) {
        e.target.checked = !e.target.checked;
        showToast(err.message);
      }
    });

    $('#rvEnableCompliance', root)?.addEventListener('change', async (e) => {
      try {
        await saveConfig({ enable_compliance: e.target.checked });
        showToast(e.target.checked ? '已默认开启抖音严格合规扫雷' : '已关闭默认合规扫雷');
      } catch (err) {
        e.target.checked = !e.target.checked;
        showToast(err.message);
      }
    });

    $('#rvAllowAsrFallback', root)?.addEventListener('change', async (e) => {
      try {
        await saveConfig({ allow_asr_fallback: e.target.checked });
        showToast(e.target.checked ? '已开启无字幕时自动语音转写' : '已关闭自动转写（默认直读字幕）');
      } catch (err) {
        e.target.checked = !e.target.checked;
        showToast(err.message);
      }
    });

    $('#rvModelSelect', root)?.addEventListener('change', async (e) => {
      const raw = String(e.target.value || '');
      let provider = '';
      let model = '';
      if (raw.includes('::')) {
        const idx = raw.indexOf('::');
        provider = raw.slice(0, idx).trim();
        model = raw.slice(idx + 2).trim();
      }
      try {
        await saveConfig({ review_ai_provider: provider, review_ai_model: model });
        showToast(provider || model ? `已切换终审模型：${provider} / ${model}` : '终审模型已恢复跟随系统设置');
      } catch (err) {
        renderModelSelect();
        showToast(err.message);
      }
    });

    $('#rvScanWatchDir', root)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const folder = $('#rvWatchDir', root).value.trim();
      if (!folder) return showToast('请先设置监听目录');
      btn.disabled = true;
      try {
        const res = await req('/api/review/scan-folder', {
          method: 'POST',
          body: JSON.stringify({
            folder,
            auto_enqueue: true,
            enable_compliance: Boolean(state.config.enable_compliance),
          }),
        });
        const n = res.enqueued?.length || 0;
        showToast(n ? `补审入队 ${n} 条未终审视频` : `目录内 ${res.total || 0} 条视频均已终审`);
        if (n) state.selectedId = res.enqueued[0].id;
        await refreshAll();
      } catch (err) {
        showToast(err.message);
      } finally {
        btn.disabled = false;
      }
    });
  }

  async function mount(element) {
    unmount();
    root = element;
    mounted = true;
    state.listSignature = '';
    state.detailSignature = '';

    root.innerHTML = `<div class="rv-page">
      <div class="hero rv-hero">
        <div>
          <span class="eyebrow">AI FINAL REVIEW</span>
          <h1>成品终审</h1>
          <p>剪映导出成片自动入队或手动提交：抖音合规扫雷 + 结构/顺序/话术四维评分 + 按时间戳定位修改清单。</p>
        </div>
        <div class="rv-hero-actions">
          <button type="button" class="button primary" id="rvPickSubtitle">选字幕文件终审</button>
          <button type="button" class="button ghost" id="rvPickVideo">选成品视频终审</button>
          <button type="button" class="button ghost" id="rvPickBatchFolder">选目录批量终审</button>
        </div>
      </div>

      <section class="panel rv-watch-bar">
        <div class="rv-watch-row">
          <div class="rv-watch-dir">
            <label for="rvWatchDir">导出监听目录</label>
            <div class="rv-watch-dir-input">
              <input id="rvWatchDir" type="text" placeholder="选择剪映成品导出目录（自动监听新增 MP4）">
              <button type="button" class="button ghost small" id="rvPickWatchDir">选择目录</button>
              <button type="button" class="button ghost small" id="rvScanWatchDir">扫描补审目录现有文件</button>
            </div>
          </div>
          <div class="rv-watch-indicator" id="rvWatcherIndicator">
            <span class="rv-dot rv-dot-idle"></span><span>读取监听状态…</span>
          </div>
        </div>
        <div class="rv-watch-switches">
          <label class="rv-switch"><input type="checkbox" id="rvWatchEnabled"><span>启用自动监听</span></label>
          <label class="rv-switch"><input type="checkbox" id="rvWatchOnlyNew" checked><span>仅监听新增文件</span></label>
          <label class="rv-switch"><input type="checkbox" id="rvEnableCompliance" checked><span>默认开启合规扫雷</span></label>
          <label class="rv-switch"><input type="checkbox" id="rvAllowAsrFallback"><span>无字幕时自动语音转写<small class="rv-switch-hint">（默认直读剪映字幕跳过转写）</small></span></label>
          <label class="rv-switch rv-model-picker" for="rvModelSelect">
            <span>终审模型</span>
            <select id="rvModelSelect" aria-label="成品终审独立模型选择" style="margin-left:6px;max-width:260px;"></select>
          </label>
        </div>
      </section>

      <div class="rv-workbench">
        <aside class="panel rv-list-panel">
          <div class="rv-list-head">
            <h2>终审队列与历史</h2>
            <div class="rv-filter-tabs" id="rvFilterTabs"></div>
          </div>
          <div class="rv-queue-list" id="rvQueueList">
            <div class="loading"><div class="spinner"></div>正在加载终审记录…</div>
          </div>
        </aside>
        <section class="panel rv-detail-panel" id="rvDetailPanel">
          <div class="loading"><div class="spinner"></div>等待加载终审详情…</div>
        </section>
      </div>
    </div>`;

    bindEvents($('.rv-page', root));
    await refreshAll();
  }

  function unmount() {
    mounted = false;
    clearTimeout(pollTimer);
    pollTimer = null;
    if (root) {
      const video = $('#rvVideoPlayer', root);
      if (video) {
        try { video.pause(); } catch {}
      }
    }
  }

  window.LiveCutReview = { mount, unmount };
})();
