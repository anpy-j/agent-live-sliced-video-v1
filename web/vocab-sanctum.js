/* 词表结界 · S2 禁用词 / 放行词实时可视化管理面板（V1 与纯净粗剪共享热生效） */
(function () {
  function esc(value) {
    return typeof escapeHtml === 'function'
      ? escapeHtml(value)
      : String(value || '').replace(/[&<>'"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[c]));
  }

  window.renderVocabSanctum = async function renderVocabSanctum(container) {
    const host = container || document.getElementById('app');
    if (!host) return;
    if (typeof setCrumb === 'function') setCrumb('词表结界 · 禁用/放行词');

    let data = await api('/api/rules/vocab');
    let searchQuery = '';
    let activeGroup = 'all';
    let lastTest = null;

    host.innerHTML = `
      <div class="settings-page">
        <div id="settingsNavSlot"></div>
        <section class="vocab-sanctum" id="vocabSanctumRoot" aria-label="词表结界管理面板">
          <header class="vs-header">
            <div>
              <div class="vs-eyebrow"><span class="vs-eyebrow-dot"></span>ARCANE VOCABULARY SANCTUM · S2 实时热生效</div>
              <h1 class="vs-title">词表结界 · 禁用 / 放行词</h1>
              <p class="vs-subtitle">所有改动即时写入本机规则并按文件修改时间热重载，V1 与「纯净粗剪」共享生效，无需重启服务。</p>
            </div>
          </header>

          <div class="vs-star-bar">
            <div class="vs-orb-card is-block">
              <div class="vs-orb-ring" aria-hidden="true">禁</div>
              <div class="vs-orb-meta"><span>生效禁用词数</span><strong id="vsStatBlocked">0</strong></div>
            </div>
            <div class="vs-orb-card is-allow">
              <div class="vs-orb-ring" aria-hidden="true">灵</div>
              <div class="vs-orb-meta"><span>自定义放行词数</span><strong id="vsStatAllowed">0</strong></div>
            </div>
            <div class="vs-orb-card is-release">
              <div class="vs-orb-ring" aria-hidden="true">解</div>
              <div class="vs-orb-meta"><span>已放开内置词数</span><strong id="vsStatReleased">0</strong></div>
            </div>
            <div class="vs-search-box">
              <label class="vs-search-label" for="vsGlobalSearch">全局星图检索</label>
              <div class="vs-search-input-wrap">
                <input id="vsGlobalSearch" class="vs-search-input" type="search" placeholder="搜索禁用词、放行词或内置词条…" autocomplete="off">
              </div>
            </div>
          </div>

          <div class="vs-columns">
            <section class="vs-glass-panel vs-col-block" aria-labelledby="vsBlockHeading">
              <div class="vs-panel-head">
                <div>
                  <h2 id="vsBlockHeading">禁语封域 · 禁用词</h2>
                  <p>命中即在 S2 规则粗筛拦截；支持粘贴逗号、顿号或换行批量添加。</p>
                </div>
                <span class="vs-badge-crimson">红线封印</span>
              </div>

              <form id="vsAddBlockForm" class="vs-add-form">
                <input id="vsBlockInput" class="vs-add-input" name="terms" placeholder="输入自定义禁用词，可用逗号/顿号批量添加…" autocomplete="off">
                <button type="submit" class="vs-btn-seal" id="vsAddBlockBtn">封印添加</button>
              </form>

              <div class="vs-subhead"><span>自定义禁用词</span><small id="vsCustomBlockCount">0 条</small></div>
              <div class="vs-pill-pool" id="vsCustomBlockPool"></div>

              <div class="vs-subhead"><span>内置禁用词表（点击一键放开 / 恢复封禁）</span><small id="vsBuiltinBlockCount">0 条</small></div>
              <div class="vs-group-tabs" id="vsGroupTabs" role="group" aria-label="内置禁用词分类筛选"></div>
              <div class="vs-builtin-grid" id="vsBuiltinGrid"></div>
            </section>

            <section class="vs-glass-panel vs-col-allow" aria-labelledby="vsAllowHeading">
              <div class="vs-panel-head">
                <div>
                  <h2 id="vsAllowHeading">灵纹放行 · 放行词</h2>
                  <p>繁转简后优先屏蔽放行片段，但同句其他真实违规词（如 1比1）仍会被拦截。</p>
                </div>
                <span class="vs-badge-jade">放行优先</span>
              </div>

              <form id="vsAddAllowForm" class="vs-add-form">
                <input id="vsAllowInput" class="vs-add-input" name="terms" placeholder="输入放行词/短语，可用逗号/顿号批量添加…" autocomplete="off">
                <button type="submit" class="vs-btn-allow" id="vsAddAllowBtn">加入放行</button>
              </form>

              <div class="vs-subhead"><span>自定义放行词</span><small id="vsCustomAllowCount">0 条</small></div>
              <div class="vs-pill-pool" id="vsCustomAllowPool"></div>

              <div class="vs-subhead"><span>内置智能放行规则</span><small id="vsSmartAllowCount">4 条</small></div>
              <div class="vs-smart-rules" id="vsSmartRules"></div>
            </section>
          </div>

          <section class="vs-mirror" aria-labelledby="vsMirrorHeading">
            <div class="vs-mirror-head">
              <div>
                <h3 id="vsMirrorHeading">灵镜试测 · 实时验词</h3>
                <p>输入任意一句直播口播，立即走当前 S2 完整规则（含热更新词表、拼音规则与场控正则）验证是否放行。</p>
              </div>
              <div class="vs-samples" id="vsSampleChips">
                <button type="button" class="vs-sample-chip" data-sample="这件万元级别，穿进专柜毫无压力">万元级别 + 穿进专柜</button>
                <button type="button" class="vs-sample-chip" data-sample="穿进专柜毫无压力但是1比1">放行词 + 1比1 同句</button>
                <button type="button" class="vs-sample-chip" data-sample="面料是百分百羊毛小香外套">百分百羊毛小香外套</button>
              </div>
            </div>
            <form id="vsMirrorForm" class="vs-mirror-form">
              <input id="vsMirrorInput" class="vs-mirror-input" placeholder="输入一句口播试测，例如：这件大衣穿进专柜毫无压力，面料是百分百羊绒…" autocomplete="off">
              <button type="submit" class="vs-btn-mirror" id="vsMirrorBtn">灵镜映照</button>
            </form>
            <div id="vsMirrorResult" aria-live="polite"></div>
          </section>

          <p class="vs-status-line" id="vsStatusLine" role="status"></p>
        </section>
      </div>
    `;

    const root = document.getElementById('vocabSanctumRoot');
    const q = sel => root.querySelector(sel);
    const setStatus = msg => { const el = q('#vsStatusLine'); if (el) el.textContent = msg; };

    function renderStats() {
      const stats = data.stats || {};
      q('#vsStatBlocked').textContent = String(stats.active_blocked_count ?? 0);
      q('#vsStatAllowed').textContent = String(stats.custom_allowed_count ?? 0);
      q('#vsStatReleased').textContent = String(stats.disabled_builtin_count ?? 0);
    }

    function renderCustomBlocked() {
      const kw = searchQuery.trim().toLowerCase();
      const all = data.custom_blocked || [];
      const visible = kw ? all.filter(t => t.toLowerCase().includes(kw)) : all;
      q('#vsCustomBlockCount').textContent = kw ? `${visible.length} / ${all.length} 条` : `${all.length} 条`;
      q('#vsCustomBlockPool').innerHTML = visible.length
        ? visible.map(term => `
            <span class="vs-pill vs-pill-custom-block">
              <span>${esc(term)}</span>
              <button type="button" class="vs-pill-del" data-del-block="${esc(term)}" aria-label="删除禁用词 ${esc(term)}" title="删除">×</button>
            </span>`).join('')
        : `<p class="vs-empty-note">${all.length ? '当前检索词下暂无匹配的自定义禁用词。' : '尚未添加自定义禁用词，可在上方输入词条并点击「封印添加」。'}</p>`;
    }

    function renderBuiltinBlocked() {
      const kw = searchQuery.trim().toLowerCase();
      const groups = data.builtin_groups || [];
      const all = data.builtin_blocked || [];

      const releasedCount = all.filter(item => !item.enabled).length;
      q('#vsGroupTabs').innerHTML = [
        `<button type="button" class="vs-group-btn ${activeGroup === 'all' ? 'active' : ''}" data-vs-group="all">全部 (${all.length})</button>`,
        releasedCount ? `<button type="button" class="vs-group-btn ${activeGroup === '__released__' ? 'active' : ''}" data-vs-group="__released__">已放开 (${releasedCount})</button>` : '',
        ...groups.map(g => `<button type="button" class="vs-group-btn ${activeGroup === g.id ? 'active' : ''}" data-vs-group="${esc(g.id)}">${esc(g.label)} (${g.enabled}/${g.total})</button>`),
      ].join('');

      const visible = all.filter(item => {
        if (activeGroup === '__released__' && item.enabled) return false;
        if (activeGroup !== 'all' && activeGroup !== '__released__' && item.group !== activeGroup) return false;
        if (kw && !item.term.toLowerCase().includes(kw) && !item.group_label.toLowerCase().includes(kw)) return false;
        return true;
      });

      q('#vsBuiltinBlockCount').textContent = `${visible.length} / ${all.length} 条`;
      q('#vsBuiltinGrid').innerHTML = visible.length
        ? visible.map(item => `
            <button type="button"
              class="vs-builtin-chip ${item.enabled ? '' : 'is-released'}"
              data-toggle-builtin="${esc(item.term)}"
              title="${item.enabled ? '点击一键放开此内置禁用词' : '当前已放开，点击恢复封禁'}">
              <span class="vs-chip-term">${esc(item.term)}</span>
              <span class="vs-chip-act">${item.enabled ? '放开' : '恢复封禁'}</span>
            </button>`).join('')
        : '<p class="vs-empty-note">当前筛选条件下没有匹配的内置禁用词。</p>';
    }

    function renderCustomAllowed() {
      const kw = searchQuery.trim().toLowerCase();
      const all = data.custom_allowed || [];
      const visible = kw ? all.filter(t => t.toLowerCase().includes(kw)) : all;
      q('#vsCustomAllowCount').textContent = kw ? `${visible.length} / ${all.length} 条` : `${all.length} 条`;
      q('#vsCustomAllowPool').innerHTML = visible.length
        ? visible.map(term => `
            <span class="vs-pill vs-pill-custom-allow">
              <span>✦ ${esc(term)}</span>
              <button type="button" class="vs-pill-del" data-del-allow="${esc(term)}" aria-label="删除放行词 ${esc(term)}" title="删除">×</button>
            </span>`).join('')
        : `<p class="vs-empty-note">${all.length ? '当前检索词下暂无匹配的放行词。' : '暂无自定义放行词，可在上方输入词条并点击「加入放行」。'}</p>`;
    }

    function renderSmartAllowRules() {
      const rules = data.builtin_allowed_rules || [];
      q('#vsSmartAllowCount').textContent = `${rules.length} 条`;
      q('#vsSmartRules').innerHTML = rules.map(rule => `
        <article class="vs-smart-card">
          <div class="vs-smart-card-head">
            <b>${esc(rule.title)}</b>
            <span>${esc(rule.badge || '内置放行')}</span>
          </div>
          <p>${esc(rule.description)}</p>
          <div class="vs-smart-examples">${(rule.examples || []).map(ex => `<code>${esc(ex)}</code>`).join('')}</div>
        </article>`).join('');
    }

    function renderMirrorResult(res) {
      const box = q('#vsMirrorResult');
      if (!box) return;
      if (!res) { box.innerHTML = ''; return; }
      const tags = [];
      (res.matched_allowed || []).forEach(t => tags.push(`<span class="vs-vtag allow">放行词：${esc(t)}</span>`));
      (res.matched_builtin_disabled || []).forEach(t => tags.push(`<span class="vs-vtag release">已放开内置词：${esc(t)}</span>`));
      (res.matched_blocked || []).forEach(item => tags.push(`<span class="vs-vtag block">${item.source === 'custom_blocked' ? '自定义禁用' : '内置禁用'}：${esc(item.term)}</span>`));
      (res.matched_pinyin || []).forEach(item => tags.push(`<span class="vs-vtag pinyin">拼音禁语：${esc(item.text)} (${esc(item.pinyin)})</span>`));
      if (!res.allowed && !tags.length && res.reason_label) {
        tags.push(`<span class="vs-vtag block">${esc(res.reason_label)}</span>`);
      }
      box.innerHTML = `
        <div class="vs-verdict ${res.allowed ? 'is-pass' : 'is-block'}">
          <div class="vs-verdict-top">
            <span class="vs-verdict-state">${res.allowed ? '✦ 灵镜通过 · 放行' : '✖ 结界拦截 · 已剔除'}</span>
            <span class="${res.allowed ? 'vs-badge-jade' : 'vs-badge-crimson'}">${esc(res.reason_label || (res.allowed ? '已放行' : '已拦截'))}</span>
          </div>
          <p class="vs-verdict-summary">${esc(res.summary || '')}</p>
          ${tags.length ? `<div class="vs-verdict-tags">${tags.join('')}</div>` : ''}
        </div>`;
    }

    function paintAll() {
      renderStats();
      renderCustomBlocked();
      renderBuiltinBlocked();
      renderCustomAllowed();
      renderSmartAllowRules();
    }

    async function runMirrorTest(textValue) {
      const text = String(textValue ?? q('#vsMirrorInput').value ?? '').trim();
      if (!text) {
        q('#vsMirrorResult').innerHTML = '';
        return;
      }
      const btn = q('#vsMirrorBtn');
      btn.disabled = true;
      try {
        lastTest = await api('/api/rules/vocab/test', {
          method: 'POST',
          body: JSON.stringify({ text }),
        });
        renderMirrorResult(lastTest);
      } catch (err) {
        q('#vsMirrorResult').innerHTML = `<div class="vs-verdict is-block"><span class="vs-verdict-state">${esc(err.message)}</span></div>`;
      } finally {
        btn.disabled = false;
      }
    }

    async function retestIfActive() {
      const current = q('#vsMirrorInput')?.value.trim();
      if (current && lastTest) {
        await runMirrorTest(current);
      }
    }

    q('#vsGlobalSearch').addEventListener('input', e => {
      searchQuery = e.target.value || '';
      renderCustomBlocked();
      renderBuiltinBlocked();
      renderCustomAllowed();
    });

    q('#vsAddBlockForm').addEventListener('submit', async e => {
      e.preventDefault();
      const input = q('#vsBlockInput');
      const btn = q('#vsAddBlockBtn');
      const raw = input.value.trim();
      if (!raw) { input.focus(); return; }
      btn.disabled = true;
      try {
        data = await api('/api/rules/vocab/block', { method: 'POST', body: JSON.stringify({ text: raw }) });
        input.value = '';
        paintAll();
        const added = data.added || [];
        const msg = added.length ? `已封印添加 ${added.length} 条禁用词并即时生效：${added.join('、')}` : '输入词条已在禁用列表中';
        setStatus(msg);
        if (typeof toast === 'function') toast(msg);
        await retestIfActive();
      } catch (err) {
        setStatus(err.message);
        if (typeof toast === 'function') toast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    q('#vsAddAllowForm').addEventListener('submit', async e => {
      e.preventDefault();
      const input = q('#vsAllowInput');
      const btn = q('#vsAddAllowBtn');
      const raw = input.value.trim();
      if (!raw) { input.focus(); return; }
      btn.disabled = true;
      try {
        data = await api('/api/rules/vocab/allow', { method: 'POST', body: JSON.stringify({ text: raw }) });
        input.value = '';
        paintAll();
        const added = data.added || [];
        const msg = added.length ? `已加入 ${added.length} 条放行词并即时生效：${added.join('、')}` : '输入词条已在放行列表中';
        setStatus(msg);
        if (typeof toast === 'function') toast(msg);
        await retestIfActive();
      } catch (err) {
        setStatus(err.message);
        if (typeof toast === 'function') toast(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    q('#vsCustomBlockPool').addEventListener('click', async e => {
      const btn = e.target.closest('[data-del-block]');
      if (!btn || btn.disabled) return;
      const term = btn.dataset.delBlock;
      btn.disabled = true;
      try {
        data = await api('/api/rules/vocab/block', { method: 'DELETE', body: JSON.stringify({ term }) });
        paintAll();
        setStatus(`已移除自定义禁用词「${term}」`);
        if (typeof toast === 'function') toast(`已删除禁用词「${term}」`);
        await retestIfActive();
      } catch (err) {
        btn.disabled = false;
        setStatus(err.message);
      }
    });

    q('#vsCustomAllowPool').addEventListener('click', async e => {
      const btn = e.target.closest('[data-del-allow]');
      if (!btn || btn.disabled) return;
      const term = btn.dataset.delAllow;
      btn.disabled = true;
      try {
        data = await api('/api/rules/vocab/allow', { method: 'DELETE', body: JSON.stringify({ term }) });
        paintAll();
        setStatus(`已移除自定义放行词「${term}」`);
        if (typeof toast === 'function') toast(`已删除放行词「${term}」`);
        await retestIfActive();
      } catch (err) {
        btn.disabled = false;
        setStatus(err.message);
      }
    });

    q('#vsGroupTabs').addEventListener('click', e => {
      const btn = e.target.closest('[data-vs-group]');
      if (!btn) return;
      activeGroup = btn.dataset.vsGroup;
      renderBuiltinBlocked();
    });

    q('#vsBuiltinGrid').addEventListener('click', async e => {
      const btn = e.target.closest('[data-toggle-builtin]');
      if (!btn || btn.disabled) return;
      const term = btn.dataset.toggleBuiltin;
      btn.disabled = true;
      try {
        data = await api('/api/rules/vocab/builtin/toggle', {
          method: 'POST',
          body: JSON.stringify({ term }),
        });
        if (activeGroup === '__released__' && !(data.disabled_builtin_blocked || []).length) {
          activeGroup = 'all';
        }
        paintAll();
        const msg = data.enabled ? `已恢复封禁内置词「${data.term}」` : `已放开内置禁用词「${data.term}」（即时热生效）`;
        setStatus(msg);
        if (typeof toast === 'function') toast(msg);
        await retestIfActive();
      } catch (err) {
        btn.disabled = false;
        setStatus(err.message);
      }
    });

    q('#vsSampleChips').addEventListener('click', e => {
      const btn = e.target.closest('[data-sample]');
      if (!btn) return;
      q('#vsMirrorInput').value = btn.dataset.sample;
      runMirrorTest(btn.dataset.sample);
    });

    q('#vsMirrorForm').addEventListener('submit', e => {
      e.preventDefault();
      runMirrorTest();
    });

    paintAll();
  };
})();
