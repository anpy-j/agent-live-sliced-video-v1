(function () {
  'use strict';

  const esc = (v) =>
    String(v ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[c]));

  async function req(url, options = {}) {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
    return data;
  }

  function showToast(msg) {
    if (typeof window.toast === 'function') {
      window.toast(msg);
      return;
    }
    const el = document.getElementById('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(el.timer);
    el.timer = setTimeout(() => el.classList.remove('show'), 2400);
  }

  async function pickLocalDirectory() {
    if (window.livecutDesktop && typeof window.livecutDesktop.pickDirectory === 'function') {
      return await window.livecutDesktop.pickDirectory();
    }
    return await req('/api/files/pick', {
      method: 'POST',
      body: JSON.stringify({ kind: 'dir' }),
    });
  }

  function pctToDecimal(pct, fallback) {
    const num = Number(pct);
    if (!Number.isFinite(num)) return fallback;
    return Number((num / 100).toFixed(4));
  }

  function decimalToPct(dec, fallback) {
    const num = Number(dec);
    if (!Number.isFinite(num)) return fallback;
    return Number((num * 100).toFixed(2));
  }

  function renderScanResult(box, data, kind) {
    if (!box) return;
    if (!data) {
      box.className = 'dedup-scan-box';
      box.innerHTML = '<span>填写本机文件夹后点击「一键检测素材数量」，实时校验可用图片与视频。</span>';
      return;
    }
    const ok = Boolean(data.exists && data.total_count > 0);
    box.className = `dedup-scan-box ${ok ? 'ok' : 'warn'}`;
    if (kind === 'stickers') {
      const sampleText = (data.sticker_samples || []).length
        ? `<div class="dedup-samples">示例：${esc(data.sticker_samples.join(' · '))}</div>`
        : '';
      box.innerHTML = `
        <div class="dedup-scan-stats">
          <span class="dedup-chip ${data.sticker_count > 0 ? 'jade' : 'gold'}">贴纸 ${Number(data.sticker_count || 0)} 个</span>
          <span>${esc(data.message || '')}</span>
        </div>
        ${sampleText}
      `;
      return;
    }
    const imgSamples = (data.image_samples || []).length
      ? `<div class="dedup-samples">图片示例：${esc(data.image_samples.join(' · '))}</div>`
      : '';
    const vidSamples = (data.video_samples || []).length
      ? `<div class="dedup-samples">视频示例：${esc(data.video_samples.join(' · '))}</div>`
      : '';
    box.innerHTML = `
      <div class="dedup-scan-stats">
        <span class="dedup-chip ${data.image_count > 0 ? 'jade' : ''}">图片 ${Number(data.image_count || 0)} 张</span>
        <span class="dedup-chip ${data.video_count > 0 ? 'cyan' : ''}">视频 ${Number(data.video_count || 0)} 个</span>
        <span>${esc(data.message || '')}</span>
      </div>
      ${imgSamples}
      ${vidSamples}
    `;
  }

  function buildFormPayload(root) {
    const q = (sel) => root.querySelector(sel);
    const checkedMode = q('input[name="dcExportMode"]:checked')?.value || 'segments';
    return {
      export_mode: checkedMode,
      draft_use_dedup_segments: Boolean(q('#dcDraftUseDedupSegments')?.checked),
      burn_subtitles: Boolean(q('#dcBurnSubtitles')?.checked),
      pip: {
        enabled: Boolean(q('#dcPipEnabled')?.checked),
        folder: (q('#dcPipFolder')?.value || '').trim(),
        image_opacity: pctToDecimal(q('#dcPipImgOpacity')?.value, 0.01),
        video_opacity: pctToDecimal(q('#dcPipVidOpacity')?.value, 0.01),
        image_rotate_deg_per_sec: Number(q('#dcPipRotateSpeed')?.value ?? 8),
        blend_mode: 'screen',
      },
      moving_signature: {
        enabled: Boolean(q('#dcSigEnabled')?.checked),
        text: (q('#dcSigText')?.value || '').trim() || '袁艺灵穿搭精选',
        opacity: pctToDecimal(q('#dcSigOpacity')?.value, 0.10),
        font_size: Number(q('#dcSigFontSize')?.value ?? 20),
        angle_deg: Number(q('#dcSigAngleDeg')?.value ?? -15),
        cycle_seconds: Number(q('#dcSigCycleSeconds')?.value ?? 32),
        margin_ratio: 0.05,
      },
      corner_stickers: {
        enabled: Boolean(q('#dcStickersEnabled')?.checked),
        folder: (q('#dcStickersFolder')?.value || '').trim(),
        peek_ratio: pctToDecimal(q('#dcStickersPeek')?.value, 0.07),
        opacity: pctToDecimal(q('#dcStickersOpacity')?.value, 0.55),
        random_rotate: Boolean(q('#dcStickersRandomRotate')?.checked),
      },
      basic_dedup: {
        micro_zoom: Boolean(q('#dcMicroZoom')?.checked),
        zoom_min: Number(q('#dcZoomMin')?.value ?? 1.02),
        zoom_max: Number(q('#dcZoomMax')?.value ?? 1.05),
        micro_color: Boolean(q('#dcMicroColor')?.checked),
        bgm_ducking: Boolean(q('#dcBgmDucking')?.checked),
        bgm_volume: Number(q('#dcBgmVolume')?.value ?? 0.14),
        strip_metadata: Boolean(q('#dcStripMetadata')?.checked),
      },
    };
  }

  function syncExportModeCards(root) {
    root.querySelectorAll('.dedup-mode-option').forEach((card) => {
      const radio = card.querySelector('input[type="radio"]');
      card.classList.toggle('is-active', Boolean(radio?.checked));
    });
  }

  function applyConfigToForm(root, cfg) {
    const q = (sel) => root.querySelector(sel);
    const pip = cfg.pip || {};
    const sig = cfg.moving_signature || {};
    const cs = cfg.corner_stickers || {};
    const basic = cfg.basic_dedup || {};

    let mode = String(cfg.export_mode || 'segments').toLowerCase();
    if (mode === 'merge') mode = 'merged';
    if (!['segments', 'merged', 'both'].includes(mode)) mode = 'segments';
    const modeRadio = q(`input[name="dcExportMode"][value="${mode}"]`);
    if (modeRadio) modeRadio.checked = true;
    syncExportModeCards(root);

    q('#dcDraftUseDedupSegments').checked = cfg.draft_use_dedup_segments !== false;

    q('#dcPipEnabled').checked = pip.enabled !== false;
    q('#dcPipFolder').value = pip.folder || '';
    q('#dcPipImgOpacity').value = decimalToPct(pip.image_opacity ?? 0.01, 1);
    q('#dcPipVidOpacity').value = decimalToPct(pip.video_opacity ?? 0.01, 1);
    q('#dcPipRotateSpeed').value = Number(pip.image_rotate_deg_per_sec ?? 8);

    q('#dcSigEnabled').checked = sig.enabled !== false;
    q('#dcSigText').value = sig.text || '袁艺灵穿搭精选';
    q('#dcSigOpacity').value = decimalToPct(sig.opacity ?? 0.10, 10);
    q('#dcSigFontSize').value = Number(sig.font_size ?? 20);
    q('#dcSigAngleDeg').value = Number(sig.angle_deg ?? -15);
    q('#dcSigCycleSeconds').value = Number(sig.cycle_seconds ?? 32);

    q('#dcStickersEnabled').checked = cs.enabled !== false;
    q('#dcStickersFolder').value = cs.folder || '';
    q('#dcStickersPeek').value = decimalToPct(cs.peek_ratio ?? 0.07, 7);
    q('#dcStickersOpacity').value = decimalToPct(cs.opacity ?? 0.55, 55);
    q('#dcStickersRandomRotate').checked = cs.random_rotate !== false;

    q('#dcBurnSubtitles').checked = Boolean(cfg.burn_subtitles);

    q('#dcMicroZoom').checked = basic.micro_zoom !== false;
    q('#dcZoomMin').value = Number(basic.zoom_min ?? 1.02);
    q('#dcZoomMax').value = Number(basic.zoom_max ?? 1.05);
    q('#dcMicroColor').checked = basic.micro_color !== false;
    q('#dcBgmDucking').checked = basic.bgm_ducking !== false;
    q('#dcBgmVolume').value = Number(basic.bgm_volume ?? 0.14);
    q('#dcStripMetadata').checked = basic.strip_metadata !== false;
  }

  async function mount(container) {
    container.innerHTML = '<div class="panel" style="padding:24px">正在加载 AI 直发成片去重配置…</div>';
    const resp = await req('/api/pipeline-lite/dedup-config');
    let currentConfig = resp.config || {};
    const fontInfo = resp.font || {};
    const configPath = resp.path || 'data/pipeline_lite_dedup.json';

    container.innerHTML = `
      <div class="dedup-page" id="dedupConfigRoot">
        <header class="dedup-hero">
          <div class="dedup-hero-copy">
            <span class="dedup-hero-kicker">AI 直发成片 · 单次 FFmpeg 一步渲染（零二次重编码）</span>
            <h1>去重配置中心</h1>
            <p>集中管理 AI 直发成片（direct_publish）的防搬运去重策略。所有启用的叠层均在单次 FFmpeg filter_complex 内一步合成，并自动把生效参数与抽中素材冻结到每次任务快照；不影响剪映草稿、V1 与视频后处理监控工厂。</p>
          </div>
          <div class="dedup-hero-actions">
            <span class="dedup-dirty-pill is-saved" id="dcStatusPill">已同步本地配置</span>
            <button type="button" class="button ghost" id="dcResetBtn">恢复默认</button>
            <button type="button" class="button primary" id="dcSaveBtn">保存配置</button>
          </div>
        </header>

        <div class="dedup-grid">
          <!-- 顶部卡片：输出模式 -->
          <section class="dedup-card is-full" data-accent="jade">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">出片</span>
                <div>
                  <h2>输出模式</h2>
                  <small>控制 AI 直发成片绿灯放行后的 MP4 输出形态（剪映 3 轨草稿、SRT 字幕与 TXT 文案始终同步生成）</small>
                </div>
              </div>
              <span class="dedup-chip jade">默认仅分段</span>
            </div>

            <div class="dedup-mode-grid" role="radiogroup" aria-label="AI 直发成片输出模式">
              <label class="dedup-mode-option" data-mode="segments">
                <input type="radio" name="dcExportMode" value="segments">
                <div class="dedup-mode-head">
                  <b>仅分段（默认）</b>
                  <span class="dedup-chip jade">推荐</span>
                </div>
                <small>仅渲染按顺序编号的独立分段 MP4 到 <code>&lt;片名&gt;-AI直发-分段/</code>（如 <code>01_xxx.mp4</code>），不生成完整合并版；保留原声/B-Roll/去重效果，移动签名跨分段连续移动。</small>
              </label>

              <label class="dedup-mode-option" data-mode="merged">
                <input type="radio" name="dcExportMode" value="merged">
                <div class="dedup-mode-head">
                  <b>完整合并</b>
                </div>
                <small>只输出一条完整合并的直发成片 <code>&lt;片名&gt;-AI直发.mp4</code>，不拆分独立分段视频。</small>
              </label>

              <label class="dedup-mode-option" data-mode="both">
                <input type="radio" name="dcExportMode" value="both">
                <div class="dedup-mode-head">
                  <b>两者都出</b>
                </div>
                <small>同时渲染完整合并 MP4 与按顺序编号的独立分段文件夹，方便直发与剪映二创兼得。</small>
              </label>
            </div>

            <div class="dedup-draft-link-bar">
              <div class="dedup-draft-link-copy">
                <b>剪映草稿直接引用已去重分段 MP4（所见即所得）</b>
                <small>默认开启：先渲染含画中画、四角露边贴纸、小号斜体移动签名与静音 B-Roll 的去重分段 MP4，再让剪映主轨直接引用这些分段并按实测精确时长对齐可编辑字幕轨；关闭则回退引用原始录像切片。</small>
              </div>
              <label class="dedup-toggle">
                <input type="checkbox" id="dcDraftUseDedupSegments">
                <span>直连去重分段</span>
              </label>
            </div>
          </section>

          <!-- 卡片 1：画中画（文件夹随机组合） -->
          <section class="dedup-card" data-accent="jade">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">01</span>
                <div>
                  <h2>画中画（文件夹随机组合）</h2>
                  <small>每次剪辑自动从指定本机文件夹随机抽取 1 张图片 + 1 个视频，以 1% 滤色（screen）叠加</small>
                </div>
              </div>
              <label class="dedup-toggle">
                <input type="checkbox" id="dcPipEnabled">
                <span>启用</span>
              </label>
            </div>

            <label class="dedup-field">
              <span>画中画素材文件夹（同时支持 .png/.jpg/.jpeg/.webp 与 .mp4/.mov）</span>
              <div class="dedup-folder-row">
                <input type="text" id="dcPipFolder" placeholder="留空则跳过不报错；填写后自动扫描图片与视频">
                <button type="button" class="button ghost small" id="dcPipPickBtn">浏览</button>
                <button type="button" class="button ghost small" id="dcPipScanBtn">一键检测素材数量</button>
              </div>
            </label>

            <div class="dedup-scan-box" id="dcPipScanResult">
              <span>点击「一键检测素材数量」检查该目录的图片与视频数量及示例文件名；缺任一类型自动优雅降级。</span>
            </div>

            <div class="dedup-fields">
              <label class="dedup-field">
                <span>图片层透明度（%）</span>
                <input type="number" id="dcPipImgOpacity" min="0.5" max="30" step="0.5">
                <small>默认 1% · 铺满画面持续平滑旋转 + 滤色</small>
              </label>
              <label class="dedup-field">
                <span>图片旋转速度（度/秒）</span>
                <input type="number" id="dcPipRotateSpeed" min="-60" max="60" step="1">
                <small>默认 8°/s（约 45 秒平稳旋转一圈）</small>
              </label>
              <label class="dedup-field">
                <span>视频层透明度（%）</span>
                <input type="number" id="dcPipVidOpacity" min="0.5" max="30" step="0.5">
                <small>默认 1% · 静音循环裁切等长 + 滤色</small>
              </label>
            </div>
          </section>

          <!-- 卡片 2：四向慢速循环移动签名 -->
          <section class="dedup-card" data-accent="cyan">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">02</span>
                <div>
                  <h2>四向慢速循环移动签名</h2>
                  <small>Pillow 预渲染精确透明 PNG 叠层，匀速遍历四角防搬运，零 Fontconfig 崩溃风险</small>
                </div>
              </div>
              <label class="dedup-toggle">
                <input type="checkbox" id="dcSigEnabled">
                <span>启用</span>
              </label>
            </div>

            <div class="dedup-font-banner">
              <span>内置开源字体：<b>${esc(fontInfo.display_name || '思源黑体（Noto Sans SC）')}</b> · ${esc(fontInfo.license || 'SIL OFL 1.1 免费可商用')}</span>
              <span class="dedup-chip ${fontInfo.available !== false ? 'jade' : 'gold'}">${fontInfo.available !== false ? '版权安全 · 已就绪' : '未检测到内置字体'}</span>
            </div>

            <div class="dedup-sig-split">
              <div class="dedup-fields" style="grid-template-columns:repeat(2,minmax(0,1fr))">
                <label class="dedup-field" style="grid-column:1/-1">
                  <span>移动签名文案</span>
                  <input type="text" id="dcSigText" maxlength="40" placeholder="袁艺灵穿搭精选">
                </label>
                <label class="dedup-field">
                  <span>透明度（%）</span>
                  <input type="number" id="dcSigOpacity" min="2" max="60" step="1">
                  <small>默认 10%</small>
                </label>
                <label class="dedup-field">
                  <span>字号（px）</span>
                  <input type="number" id="dcSigFontSize" min="12" max="48" step="1">
                  <small>默认 20（小号克制）</small>
                </label>
                <label class="dedup-field">
                  <span>倾斜角度（°）</span>
                  <input type="number" id="dcSigAngleDeg" min="-45" max="45" step="1">
                  <small>默认 -15°（抗锯齿斜体）</small>
                </label>
                <label class="dedup-field">
                  <span>循环周期（秒）</span>
                  <input type="number" id="dcSigCycleSeconds" min="8" max="120" step="1">
                  <small>默认 32 秒（每段 8 秒）</small>
                </label>
              </div>

              <div class="dedup-trajectory-card" aria-label="四向循环轨迹示意">
                <svg viewBox="0 0 180 220" role="img" aria-label="左上到右下到右上到左下循环轨迹">
                  <defs>
                    <marker id="dcArrowJade" markerWidth="7" markerHeight="7" refX="5" refY="3.5" orient="auto">
                      <polygon points="0 0, 7 3.5, 0 7" fill="#5ff0d6"/>
                    </marker>
                    <marker id="dcArrowCyan" markerWidth="7" markerHeight="7" refX="5" refY="3.5" orient="auto">
                      <polygon points="0 0, 7 3.5, 0 7" fill="#6fd6ff"/>
                    </marker>
                  </defs>
                  <rect x="14" y="12" width="152" height="196" rx="14" fill="rgba(11,18,34,0.85)" stroke="rgba(136,168,232,0.3)" stroke-width="1.5"/>
                  <!-- 1: TL -> BR -->
                  <line x1="34" y1="34" x2="142" y2="180" stroke="#5ff0d6" stroke-width="2" stroke-dasharray="4 3" marker-end="url(#dcArrowJade)"/>
                  <!-- 2: BR -> TR -->
                  <line x1="146" y1="184" x2="146" y2="40" stroke="#6fd6ff" stroke-width="2" marker-end="url(#dcArrowCyan)"/>
                  <!-- 3: TR -> BL -->
                  <line x1="144" y1="34" x2="38" y2="180" stroke="#5ff0d6" stroke-width="2" stroke-dasharray="4 3" marker-end="url(#dcArrowJade)"/>
                  <!-- 4: BL -> TL -->
                  <line x1="34" y1="184" x2="34" y2="40" stroke="#6fd6ff" stroke-width="2" marker-end="url(#dcArrowCyan)"/>
                  <circle cx="34" cy="34" r="6" fill="#5ff0d6"/>
                  <circle cx="146" cy="184" r="6" fill="#f2ca8a"/>
                  <circle cx="146" cy="34" r="6" fill="#6fd6ff"/>
                  <circle cx="34" cy="184" r="6" fill="#ac8dff"/>
                  <text x="22" y="26" fill="#eaf1ff" font-size="10">①左上</text>
                  <text x="122" y="202" fill="#f2ca8a" font-size="10">②右下</text>
                  <text x="122" y="26" fill="#6fd6ff" font-size="10">③右上</text>
                  <text x="22" y="202" fill="#ac8dff" font-size="10">④左下</text>
                </svg>
                <small>①左上 → ②右下 → ③右上 → ④左下 → ①左上</small>
              </div>
            </div>
          </section>

          <!-- 卡片 3：四角露边贴纸 -->
          <section class="dedup-card" data-accent="violet">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">03</span>
                <div>
                  <h2>四角露边贴纸</h2>
                  <small>默认开启；四角优雅露边清晰可见且不遮挡主播与主体，留空自动使用内置零版权精致角标</small>
                </div>
              </div>
              <label class="dedup-toggle">
                <input type="checkbox" id="dcStickersEnabled">
                <span>启用</span>
              </label>
            </div>

            <label class="dedup-field">
              <span>贴纸文件夹（支持 .png/.gif/.webp，留空使用内置柔光/星光角标兜底）</span>
              <div class="dedup-folder-row">
                <input type="text" id="dcStickersFolder" placeholder="留空即自动程序化生成零版权柔光/星光角标">
                <button type="button" class="button ghost small" id="dcStickersPickBtn">浏览</button>
                <button type="button" class="button ghost small" id="dcStickersScanBtn">检测贴纸数量</button>
              </div>
            </label>

            <div class="dedup-scan-box" id="dcStickersScanResult">
              <span>未配置自定义文件夹时，开启后将自动使用零版权程序化柔光/星光角标素材兜底。</span>
            </div>

            <div class="dedup-fields">
              <label class="dedup-field">
                <span>四角露边比例（%）</span>
                <input type="number" id="dcStickersPeek" min="2" max="16" step="0.5">
                <small>默认 7% · 四角优雅露边不挡主体</small>
              </label>
              <label class="dedup-field">
                <span>贴纸透明度（%）</span>
                <input type="number" id="dcStickersOpacity" min="2" max="90" step="1">
                <small>默认 55% · 肉眼清晰精致</small>
              </label>
              <label class="dedup-field" style="align-content:center">
                <span>每次随机轮换与微转</span>
                <label class="dedup-toggle" style="margin-top:4px">
                  <input type="checkbox" id="dcStickersRandomRotate">
                  <span>启用随机轮换</span>
                </label>
              </label>
            </div>
          </section>

          <!-- 卡片 4：版权烧录字幕开关 -->
          <section class="dedup-card" data-accent="gold">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">04</span>
                <div>
                  <h2>版权硬字幕烧录开关</h2>
                  <small>默认关闭，成片画面干净无硬字幕，方便导入剪映后统一套用品牌花字</small>
                </div>
              </div>
              <label class="dedup-toggle">
                <input type="checkbox" id="dcBurnSubtitles">
                <span>烧录硬字幕</span>
              </label>
            </div>

            <div class="dedup-note-box">
              <p style="margin:0 0 8px"><strong>关闭（推荐默认）：</strong>直发 MP4 不烧录硬字幕，画面留白供剪映人工添加样式字幕；<strong>完全不影响</strong>剪映 3 轨草稿中的完整字幕轨，以及同目录导出的 <code>.srt</code> 字幕文件与 <code>.txt</code> 纯文案清单。</p>
              <p style="margin:0"><strong>开启：</strong>在单次 FFmpeg 渲染中直接烧录纠错简体 ASS 字幕，强制使用仓库内置免费开源 <strong>思源黑体（Noto Sans SC · SIL OFL 1.1）</strong>，彻底杜绝微软雅黑等商业字体侵权风险。</p>
            </div>
          </section>

          <!-- 卡片 5：基础去重与 BGM 人声避让 -->
          <section class="dedup-card is-full" data-accent="jade">
            <div class="dedup-card-head">
              <div class="dedup-card-title">
                <span class="dedup-card-index">05</span>
                <div>
                  <h2>基础去重与 BGM 人声避让</h2>
                  <small>微缩放裁切、微调色、BGM 避让与元数据抹除全部显化可控，单次渲染无二次重编码</small>
                </div>
              </div>
            </div>

            <div class="dedup-basic-list">
              <div class="dedup-basic-item">
                <div class="dedup-basic-item-head">
                  <b>微缩放中心裁切（Micro Zoom）</b>
                  <label class="dedup-toggle"><input type="checkbox" id="dcMicroZoom"><span>启用</span></label>
                </div>
                <small>每条成片按种子在区间内做肉眼无感的居中微缩放裁切，打破画面像素指纹。</small>
                <div class="dedup-fields">
                  <label class="dedup-field">
                    <span>最小倍率</span>
                    <input type="number" id="dcZoomMin" min="1.00" max="1.12" step="0.01">
                  </label>
                  <label class="dedup-field">
                    <span>最大倍率</span>
                    <input type="number" id="dcZoomMax" min="1.00" max="1.15" step="0.01">
                  </label>
                </div>
              </div>

              <div class="dedup-basic-item">
                <div class="dedup-basic-item-head">
                  <b>BGM 人声避让（Sidechain Ducking）</b>
                  <label class="dedup-toggle"><input type="checkbox" id="dcBgmDucking"><span>启用</span></label>
                </div>
                <small>自动从音频素材库读取 BGM 循环铺底，主播开口时自动压低配乐突出人声。</small>
                <label class="dedup-field">
                  <span>BGM 基础音量（0.02 – 0.45）</span>
                  <input type="number" id="dcBgmVolume" min="0.02" max="0.45" step="0.01">
                </label>
              </div>

              <div class="dedup-basic-item">
                <div class="dedup-basic-item-head">
                  <b>微调色（亮度 / 对比度 / 饱和度）</b>
                  <label class="dedup-toggle"><input type="checkbox" id="dcMicroColor"><span>启用</span></label>
                </div>
                <small>极轻微色彩微扰（亮度 ±1.2%、对比度 1.01–1.035、饱和度 1.01–1.045），保持服装真实显色不偏色。</small>
              </div>

              <div class="dedup-basic-item">
                <div class="dedup-basic-item-head">
                  <b>抹除元数据（-map_metadata -1）</b>
                  <label class="dedup-toggle"><input type="checkbox" id="dcStripMetadata"><span>启用</span></label>
                </div>
                <small>彻底清除源录像的编码器签名、拍摄设备与章节元信息，输出干净直发成片。</small>
              </div>
            </div>
          </section>
        </div>

        <footer class="dedup-meta-foot">
          <span>独立配置文件：<code>${esc(configPath)}</code></span>
          <span>仅作用于「AI 直发成片（direct_publish）」，不影响旧 V1 / 爆款精剪 / 纯净粗剪 / 成品终审 / 视频后处理。</span>
        </footer>
      </div>
    `;

    const root = container.querySelector('#dedupConfigRoot');
    const statusPill = root.querySelector('#dcStatusPill');
    const saveBtn = root.querySelector('#dcSaveBtn');
    const resetBtn = root.querySelector('#dcResetBtn');

    function setDirty(dirty) {
      if (!statusPill) return;
      if (dirty) {
        statusPill.textContent = '有未保存更改';
        statusPill.className = 'dedup-dirty-pill is-dirty';
      } else {
        statusPill.textContent = '已同步本地配置';
        statusPill.className = 'dedup-dirty-pill is-saved';
      }
    }

    applyConfigToForm(root, currentConfig);

    async function runScan(kind) {
      const input = root.querySelector(kind === 'stickers' ? '#dcStickersFolder' : '#dcPipFolder');
      const box = root.querySelector(kind === 'stickers' ? '#dcStickersScanResult' : '#dcPipScanResult');
      const folder = (input?.value || '').trim();
      if (!folder) {
        renderScanResult(box, {
          exists: false,
          total_count: 0,
          image_count: 0,
          video_count: 0,
          sticker_count: 0,
          message: kind === 'stickers'
            ? '未填写贴纸目录，开启时将自动使用内置零版权柔光/星光角标兜底'
            : '未填写画中画目录，渲染时将自动跳过画中画叠加不报错',
        }, kind);
        return;
      }
      box.innerHTML = '<span>正在扫描本机文件夹…</span>';
      try {
        const res = await req('/api/pipeline-lite/dedup-config/scan-folder', {
          method: 'POST',
          body: JSON.stringify({ folder, kind }),
        });
        renderScanResult(box, res, kind);
      } catch (err) {
        renderScanResult(box, { exists: false, total_count: 0, message: err.message }, kind);
      }
    }

    root.addEventListener('input', () => setDirty(true));
    root.addEventListener('change', (ev) => {
      if (ev.target && ev.target.name === 'dcExportMode') {
        syncExportModeCards(root);
      }
      setDirty(true);
    });

    root.querySelector('#dcPipScanBtn').addEventListener('click', () => runScan('pip'));
    root.querySelector('#dcStickersScanBtn').addEventListener('click', () => runScan('stickers'));

    root.querySelector('#dcPipPickBtn').addEventListener('click', async () => {
      try {
        const picked = await pickLocalDirectory();
        if (!picked || picked.cancelled || !picked.path) return;
        root.querySelector('#dcPipFolder').value = picked.path;
        setDirty(true);
        await runScan('pip');
      } catch (err) {
        showToast(err.message);
      }
    });

    root.querySelector('#dcStickersPickBtn').addEventListener('click', async () => {
      try {
        const picked = await pickLocalDirectory();
        if (!picked || picked.cancelled || !picked.path) return;
        root.querySelector('#dcStickersFolder').value = picked.path;
        setDirty(true);
        await runScan('stickers');
      } catch (err) {
        showToast(err.message);
      }
    });

    saveBtn.addEventListener('click', async () => {
      saveBtn.disabled = true;
      try {
        const payload = buildFormPayload(root);
        const saved = await req('/api/pipeline-lite/dedup-config', {
          method: 'PUT',
          body: JSON.stringify(payload),
        });
        currentConfig = saved.config || payload;
        applyConfigToForm(root, currentConfig);
        setDirty(false);
        showToast('去重配置已保存');
      } catch (err) {
        showToast(err.message);
      } finally {
        saveBtn.disabled = false;
      }
    });

    resetBtn.addEventListener('click', async () => {
      resetBtn.disabled = true;
      try {
        const resetResp = await req('/api/pipeline-lite/dedup-config/reset', {
          method: 'POST',
          body: '{}',
        });
        currentConfig = resetResp.config || {};
        applyConfigToForm(root, currentConfig);
        renderScanResult(root.querySelector('#dcPipScanResult'), null, 'pip');
        renderScanResult(root.querySelector('#dcStickersScanResult'), null, 'stickers');
        setDirty(false);
        showToast('已恢复默认去重配置');
      } catch (err) {
        showToast(err.message);
      } finally {
        resetBtn.disabled = false;
      }
    });

    if (currentConfig.pip?.folder) await runScan('pip');
    if (currentConfig.corner_stickers?.folder) await runScan('stickers');
  }

  window.LiveCutDedupConfig = { mount };
})();
