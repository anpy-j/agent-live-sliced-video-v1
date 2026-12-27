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
    config: { watch_enabled: false, watch_dir: '', watch_only_new: true, enable_compliance: true },
    watcher: null,
    queueLength: 0,
    items: [],
    counts: { all: 0, rework: 0, minor_fix: 0, pass: 0, running: 0, failed: 0 },
    filter: 'all',
    selectedId: null,
    detail: null,
    detailSignature: '',
    listSignature: '',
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
      const scoreHtml = item.overall_score != null ? `<span class="rv-score-pill">${item.overall_score}分</span>` : '';
      const compHtml = item.compliance_count > 0 ? `<span class="rv-comp-pill">违规 ${item.compliance_count}</span>` : '';
      return `<article class="rv-item ${selected ? 'active' : ''}" data-rv-select="${esc(item.id)}">
        <div class="rv-item-top">
          <b class="rv-item-name" title="${esc(item.file_name)}">${esc(item.file_name)}</b>
          ${badgeHtml(item)}
        </div>
        <div class="rv-item-meta">
          <span class="rv-src-tag rv-src-${esc(item.source)}">${esc(srcLabel)}</span>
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

    const sig = JSON.stringify([item.id, item.status, item.updated_at, item.error, item.result]);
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

    box.innerHTML = `
      <div class="rv-detail-head">
        <div class="rv-detail-title">
          <div class="rv-detail-badges">
            ${badgeHtml(item)}
            ${res ? `<span class="rv-overall-score"><b>${res.overall_score ?? '-'}</b><small>/ 100</small></span>` : ''}
            ${res?.degraded ? '<span class="rv-cat-tag">规则兜底模式</span>' : ''}
            <span class="rv-src-tag rv-src-${esc(item.source)}">${esc(SOURCE_LABELS[item.source] || '手动')}</span>
          </div>
          <h2 title="${esc(item.file_path)}">${esc(item.file_name)}</h2>
          <p class="rv-one-line">${esc(res?.one_line_summary || item.file_path)}</p>
        </div>
        ${headerActions}
      </div>
      <div class="rv-player-wrap">
        <video id="rvVideoPlayer" data-item-id="${esc(item.id)}" controls preload="metadata" src="/api/review/video/${encodeURIComponent(item.id)}"></video>
        <div class="rv-player-meta">
          <span>时长：${item.duration_sec ? fmtDur(item.duration_sec) : '—'}</span>
          <span>子句：${item.clause_count || clauses.length || 0} 句</span>
          <span>合规扫雷：${item.enable_compliance ? '已开启' : '未开启'}</span>
          <span>命中违规：${(item.compliance_hits || []).length} 处</span>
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
      const [statusData, listData] = await Promise.all([
        req('/api/review/status'),
        req('/api/review/list'),
      ]);
      if (!mounted) return;
      state.config = statusData.config || state.config;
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
      poll_interval_sec: updated.poll_interval_sec,
    };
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
        const text = buildCopyChecklist(state.detail);
        try {
          await navigator.clipboard.writeText(text);
          showToast('修改清单已复制到剪贴板');
        } catch {
          const ta = document.createElement('textarea');
          ta.value = text;
          document.body.appendChild(ta);
          ta.select();
          document.execCommand('copy');
          ta.remove();
          showToast('修改清单已复制到剪贴板');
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
          <button type="button" class="button primary" id="rvPickVideo">选成品 MP4 终审</button>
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
