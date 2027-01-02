const $ = (selector, root=document) => root.querySelector(selector);
const $$ = (selector, root=document) => [...root.querySelectorAll(selector)];
const app = $('#app');
const state = { dashboard:null, job:null, poll:null, mcp:null, selectedStage:null, jianying:null, jianyingAbort:null, draftLibrary:{query:'',pipelineVersion:'direct_publish',folder:'__none__'}, label:{session:null,decisions:{},sel:{},patch:null}, clausesJob:null, clausesData:null, clausesFilter:'s2' };
const labels = {queued:'排队中',running:'执行中',waiting_input:'待继续',completed:'已完成',failed:'执行失败',cancelled:'已取消',pending:'等待',succeeded:'完成'};
const stageLabels = {claim_extract:'信息提取',claim_group:'语义归组',order_prune:'去水审校',asr:'语音转写与切分',filter:'规则粗筛',judge:'AI 可用性判定',order:'AI 精选编排',render:'渲染成片',clean:'AI 语义去杂',draft:'直写剪映草稿',story:'AI 文案与字幕校对',vision:'视觉巡检与静音垫镜',gate:'发布质检门',deliver:'草稿与直发交付'};
const pluginStageIds = ['claim_extract','claim_group','order_prune'];
const reasonLabels = {too_short:'文本过短',non_chinese:'中文占比低',duration_gate:'时长不足',pinyin_rule:'拼音规则',repetition_rule:'重复限制规则',hard_vocab:'违禁词',stage_chatter:'场控话术',malformed_speech:'病句/口误',duplicate:'重复',literal_duplicate:'字面重复',semantic_duplicate:'语义重复',invalid_bounds:'时间异常'};
const icons = {
  video:'<svg viewBox="0 0 24 24"><rect x="3" y="5" width="14" height="14" rx="2"/><path d="m17 10 4-2v8l-4-2z"/></svg>',
  file:'<svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v5h5M9 13h6M9 17h6"/></svg>',
  image:'<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m4 17 5-5 4 4 2-2 5 4"/></svg>',
  folder:'<svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h9a1 1 0 0 1 1 1v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
  empty:'<svg viewBox="0 0 24 24"><path d="M4 7h16v12H4zM8 4h8v3"/><path d="M9 12h6"/></svg>',
  arrow:'<svg viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></svg>'
};

async function api(url, options={}) {
  const response = await fetch(url, {headers:{'Content-Type':'application/json',...(options.headers||{})}, ...options});
  const contentType=response.headers.get('content-type')||'';
  if(!contentType.includes('application/json')){
    throw new Error('后台服务未加载当前页面所需接口，请完全退出并重启 LiveCut 后台服务');
  }
  const data = await response.json().catch(()=>({}));
  if (!response.ok) throw new Error(data.error || `请求失败 ${response.status}`);
  return data;
}
function escapeHtml(value=''){return String(value).replace(/[&<>'"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));}
function formatTime(value){if(!value)return '—';const d=new Date(value);return new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}).format(d);}
function formatExactTime(value){if(!value)return '—';const d=new Date(value);return new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(d);}
function durationText(seconds=0){seconds=Math.max(0,Math.floor(seconds));const h=Math.floor(seconds/3600),m=Math.floor(seconds%3600/60),s=seconds%60;return h?`${h} 小时 ${m} 分`:m?`${m} 分 ${s} 秒`:`${s} 秒`;}
function bytes(value=0){if(value<1024)return `${value} B`;if(value<1048576)return `${(value/1024).toFixed(1)} KB`;return `${(value/1048576).toFixed(1)} MB`;}
function stageLabel(id){return id?(stageLabels[id]||id):'';}
function status(value){return `<span class="status ${escapeHtml(value||'')}">${labels[value]||value||'—'}</span>`;}
function editCountText(j){const n=Number(j.edit_count||0);return n>0?` ×${n}`:'';}
function statusCell(j){
  if(j.status==='completed'){
    if(j.delivered)return `<span class="status delivered">已剪辑${editCountText(j)}</span>`;
    return `<button type="button" class="status completed status-click" data-mark-delivered="${escapeHtml(j.id)}" title="点击标记为已剪辑">已完成${editCountText(j)}</button>`;
  }
  return status(j.status);
}
function toast(message){const el=$('#toast');el.textContent=message;el.classList.add('show');clearTimeout(el.timer);el.timer=setTimeout(()=>el.classList.remove('show'),2400);}
function loading(){app.innerHTML='<div class="loading"><div class="spinner"></div>正在读取本地任务状态</div>';}
function setCrumb(text){$('#pageCrumb').textContent=text;$$('[data-nav]').forEach(x=>{const active=location.hash.includes(x.dataset.nav);x.classList.toggle('active',active);if(active)x.setAttribute('aria-current','page');else x.removeAttribute('aria-current')});}
function jobFlags(job){return {active:['queued','running'].includes(job.status)};}
function jobStageLabel(job,id,stored=''){
  if(job?.pipeline_version==='draft_clean'){
    return ({asr:'音频缓存转写',clean:'AI 语义去杂',draft:'直写剪映草稿'})[id]||stored||stageLabel(id);
  }
  if(job?.pipeline_version==='direct_publish'){
    return ({asr:'音频缓存转写',story:'AI 文案与字幕校对',vision:'视觉巡检与静音垫镜',gate:'发布质检门',deliver:'草稿与直发交付'})[id]||stored||stageLabel(id);
  }
  if(job?.pipeline_version==='clean_cut'){
    return ({asr:'语音转写与切分',filter:'规则粗筛',render:'合片渲染与字幕'})[id]||stored||stageLabel(id);
  }
  if(job?.pipeline_version==='pro_cut'){
    return ({judge:'爆款精剪 语义评分判定',order:'爆款精剪 黄金钩子编排',render:'爆款精剪 渲染与后处理'})[id]||stored||stageLabel(id);
  }
  if(job?.pipeline_version==='v2'){
    return ({judge:'V2 完整表达整理',order:'V2 成片编排',review:'V2 成片验收'})[id]||stored||stageLabel(id);
  }
  if(job?.pipeline_version==='v3'&&id==='order')return 'V3 AI 精选编排';
  if(job?.job_type==='remix'){
    const remixLabels={asr:'片段文字识别',filter:'文字字面去重',judge:'语义去重与分类',order:'动态内容重排',render:'生成新成片'};
    return remixLabels[id]||stored||stageLabel(id);
  }
  return stored||stageLabel(id);
}
function pipelineVersionDisplay(version){
  if(version==='direct_publish')return 'AI 直发成片';
  if(version==='draft_clean')return 'AI 去杂底稿';
  if(version==='pro_cut')return '爆款精剪';
  if(version==='clean_cut')return '纯净粗剪';
  return String(version||'v1').toUpperCase();
}
function jobTypeTag(job){
  if(job.pipeline_version==='direct_publish')return `<span class="pipeline-version-tag">${job.job_type==='timeline'?'剪映草稿 · ':''}AI 直发成片</span>`;
  if(job.pipeline_version==='draft_clean')return `<span class="pipeline-version-tag clean-cut-tag">${job.job_type==='timeline'?'剪映草稿 · ':''}AI 去杂底稿</span>`;
  if(job.pipeline_version==='clean_cut')return `<span class="pipeline-version-tag clean-cut-tag">${job.job_type==='timeline'?'剪映草稿 · ':''}纯净粗剪</span>`;
  if(job.pipeline_version==='pro_cut')return `<span class="pipeline-version-tag">${job.job_type==='timeline'?'剪映草稿 · ':''}爆款精剪</span>`;
  if(job.pipeline_version==='v2')return '<span class="pipeline-version-tag">V2 剪辑</span>';
  if(job.job_type==='remix')return '<span class="timeline-tag">成片重组</span>';
  const version=['direct_publish','draft_clean','v1','pro_cut','v2','v3','clean_cut'].includes(job.pipeline_version)?job.pipeline_version:'v1';
  return `<span class="timeline-tag">${job.job_type==='timeline'?'剪映草稿 · ':''}${version.toUpperCase()}</span>`;
}
function jobAiConfigurationText(job){
  if(job?.pipeline_version==='clean_cut')return '纯净粗剪 · 零 AI 调用（本地规则直出合片 + SRT 字幕 + TXT 文案）';
  try{
    const config=typeof job.remote_model_json==='string'?JSON.parse(job.remote_model_json):job.remote_model_json;
    if(!config)return 'AI 配置将在首次执行时确定';
    const names={auto:'自动选择',workbuddy:'WorkBuddy',opencode:'OpenCode',codex:'Codex',antigravity:'Antigravity',api:'API 直连'};
    return `本次 AI 配置：${config.ai_engine==='jev'?'JEV':names[config.ai_provider]||config.ai_provider||'自动选择'} · ${config.ai_model||'auto'}`;
  }catch{return 'AI 配置无法读取，请重试任务更新配置'}
}
function jobTargetText(job,prefix='目标'){
  if(job.pipeline_version==='draft_clean')return ' · 语义去杂直写剪映草稿';
  if(job.pipeline_version==='clean_cut')return ' · 全部有效片段直出';
  if(job.job_type==='remix')return ' · 全部去重后片段';
  return job.target_seconds?` · ${prefix} ${escapeHtml(job.target_seconds)}s`:'';
}

function jobRows(jobs){
  if(!jobs.length)return `<div class="empty">${icons.empty}<h3>还没有剪辑任务</h3><p>添加第一段直播素材，系统会自动完成转写、粗筛、判定、排序与渲染。</p><button class="button primary" data-new-job>新建剪辑任务</button></div>`;
  return `<table class="jobs-table"><thead><tr><th>任务</th><th>当前节点</th><th>进度</th><th>状态</th><th>操作</th></tr></thead><tbody>${jobs.map(j=>{const folder=j.deliverables||{};return `<tr>
<td><div class="job-name"><span class="job-thumb">${icons.video}</span><div><b>${escapeHtml(j.title)}</b>${jobTypeTag(j)}<small>${escapeHtml(j.source_path)}${jobTargetText(j)}</small></div></div></td>
    <td><small>${escapeHtml(j.current_stage?jobStageLabel(j,j.current_stage):'—')}</small></td>
    <td><div class="progress"><div class="progress-line"><i style="width:${Math.max(2,Math.min(100,j.progress||0))}%"></i></div><small>${Math.round(j.progress||0)}% · ${formatTime(j.updated_at)}</small></div></td>
    <td>${statusCell(j)}</td>
    <td><div class="job-row-actions">
      <button class="link-button" data-open-job="${escapeHtml(j.id)}">详情</button>
      ${j.status==='completed'&&folder.exists?`<button class="link-button" data-open-folder="${escapeHtml(j.id)}">打开文件夹</button>`:''}
      <button class="link-button" data-restart-job="${escapeHtml(j.id)}" data-job-title="${escapeHtml(j.title)}">重置</button>
      <button class="link-button text-danger" data-delete-job="${escapeHtml(j.id)}" data-job-title="${escapeHtml(j.title)}">删除</button>
    </div></td></tr>`}).join('')}</tbody></table>`;
}

async function renderDashboard(){
  setCrumb('任务总览');loading();const data=await api('/api/dashboard');state.dashboard=data;
  $('#queueBadge').textContent=data.active;
  const counts=data.counts||{},running=counts.running||0,done=counts.completed||0,failed=counts.failed||0;
  app.innerHTML=`<div class="hero"><div><span class="eyebrow">创作工作空间</span><h1>任务总览</h1><p>掌握剪辑进度，管理每一次创作与成片。</p></div><button class="button primary" data-new-job>${icons.video}添加直播素材</button></div>
  <div class="stat-grid"><div class="stat-card"><span>队列任务</span><strong>${data.active}</strong><small>等待或正在执行</small></div><div class="stat-card"><span>执行中</span><strong>${running}</strong><small>本地工作进程</small></div><div class="stat-card"><span>已完成</span><strong>${done}</strong><small>可查看与播放</small></div><div class="stat-card"><span>失败</span><strong>${failed}</strong><small>需要重新开始</small></div></div>
  <div class="panel"><div class="panel-head"><div><h2>最近任务</h2><p>按创建时间排列</p></div><a class="link-button" href="#/queue">查看全部</a></div>${jobRows(data.jobs.slice(0,8))}</div>`;
  bindCommon();
}

async function renderQueue(){
  setCrumb('剪辑队列');loading();
  const filters={all:'全部',running:'执行中',waiting_input:'待继续',queued:'排队中',completed:'已完成',failed:'失败',cancelled:'已取消'},selected=state.queueFilter||'all';
  const group=state.queueGroup||'status',query=state.queueQuery||'';
  const params=new URLSearchParams({page:state.queuePage||1,page_size:state.queuePageSize||20,status:selected,q:query,group});
  const request=state.queueRequest=(state.queueRequest||0)+1;
  const data=await api('/api/jobs?'+params);
  if(request!==state.queueRequest||location.hash!=='#/queue')return;
  state.queuePage=data.page;
  const jobs=data.jobs,counts=data.counts||{},total=data.total;
  const rows=jobs.length?compactQueueRows(jobs,group):total===0&&(query||selected!=='all')?`<div class="empty">${icons.empty}<h3>${query?'没有找到匹配的任务':`暂无${filters[selected]}任务`}</h3><p>试试其他关键词，或清除筛选查看全部任务。</p><button class="button ghost small" id="clearQueueFilters">查看全部任务</button></div>`:compactQueueRows([]);
  app.innerHTML=`<div class="queue-toolbar"><button class="icon-button queue-mobile-menu" id="queueMenu" aria-label="打开导航"><svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button><button type="button" class="button ghost small queue-filter${selected!=='all'?' active':''}" data-queue-menu="queueFilterMenu" aria-expanded="false" aria-controls="queueFilterMenu" aria-haspopup="menu"><svg viewBox="0 0 24 24"><path d="M4 5h16l-6 7v6l-4 2v-8z"/></svg>${selected==='all'?'筛选':filters[selected]}</button><div id="queueFilterMenu" class="queue-action-menu queue-filter-menu" popover="auto" role="menu" aria-label="任务状态筛选">${Object.entries(filters).map(([value,label])=>`<button type="button" role="menuitemradio" aria-checked="${selected===value}" data-queue-filter="${value}">${label}</button>`).join('')}</div><button class="button primary small" data-new-job><svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>添加任务</button></div>${rows}`;
  const toolbar=$('.queue-toolbar');
  toolbar.insertAdjacentHTML('afterend',`<div class="queue-controls"><form id="queueSearchForm" role="search"><input id="queueSearch" type="search" placeholder="搜索任务名称或素材路径" aria-label="搜索任务" value="${escapeHtml(query)}"><button class="button ghost small" type="submit">搜索</button></form><label>分组<select id="queueGroup" aria-label="任务分组"><option value="status" ${group==='status'?'selected':''}>按状态</option><option value="date" ${group==='date'?'selected':''}>按创建日期</option><option value="none" ${group==='none'?'selected':''}>不分组</option></select></label><span class="queue-result-count" role="status">共 ${total} 个任务</span></div>`);
  toolbar.insertAdjacentHTML('afterbegin','<strong class="queue-heading">剪辑队列</strong>');
  app.insertAdjacentHTML('beforeend',`<nav class="queue-pagination" aria-label="队列分页"><label>每页<select id="queuePageSize" aria-label="每页任务数">${[20,50,100].map(size=>`<option value="${size}" ${size===data.page_size?'selected':''}>${size} 条</option>`).join('')}</select></label><span>${total?(data.page-1)*data.page_size+1:0}–${Math.min(data.page*data.page_size,total)} / ${total}</span><div class="queue-page-buttons"><button class="button ghost small" data-queue-page="1" ${data.page<=1?'disabled':''} aria-label="第一页">首页</button><button class="button ghost small" data-queue-page="${data.page-1}" ${data.page<=1?'disabled':''}>上一页</button><span aria-live="polite">${data.page} / ${data.pages} 页</span><button class="button ghost small" data-queue-page="${data.page+1}" ${data.page>=data.pages?'disabled':''}>下一页</button><button class="button ghost small" data-queue-page="${data.pages}" ${data.page>=data.pages?'disabled':''} aria-label="最后一页">末页</button></div></nav>`);
  $('#queueBadge').textContent=(counts.queued||0)+(counts.running||0);
  $('#queueSearchForm').addEventListener('submit',event=>{event.preventDefault();state.queueQuery=$('#queueSearch').value.trim();state.queuePage=1;route();});
  $('#queueSearch').addEventListener('search',()=>{if(!$('#queueSearch').value){state.queueQuery='';state.queuePage=1;route();}});
  $('#queueGroup').addEventListener('change',event=>{state.queueGroup=event.target.value;state.queuePage=1;route();});
  $('#queuePageSize').addEventListener('change',event=>{state.queuePageSize=Number(event.target.value);state.queuePage=1;route();});
  $('#clearQueueFilters')?.addEventListener('click',()=>{state.queueFilter='all';state.queueQuery='';state.queuePage=1;route();});
  $$('[data-queue-page]').forEach(button=>button.addEventListener('click',()=>{state.queuePage=Number(button.dataset.queuePage);window.scrollTo(0,0);route();}));
  $('#queueMenu').addEventListener('click',()=>$('.sidebar').classList.toggle('open'));
  bindCommon();
  $$('[data-queue-filter]').forEach(button=>button.addEventListener('click',()=>{
    state.queueFilter=button.dataset.queueFilter;
    state.queuePage=1;
    route();
  }));
  $$('[data-queue-menu]').forEach(button=>{
    const menu=document.getElementById(button.dataset.queueMenu);
    button.addEventListener('click',()=>{
      if(menu.matches(':popover-open')){menu.hidePopover();return;}
      menu.showPopover();
      const rect=button.getBoundingClientRect(),height=menu.offsetHeight;
      menu.style.left=`${Math.max(8,Math.min(innerWidth-menu.offsetWidth-8,rect.right-menu.offsetWidth))}px`;
      menu.style.top=`${rect.bottom+height+8>innerHeight?Math.max(8,rect.top-height-6):rect.bottom+6}px`;
    });
    menu.addEventListener('toggle',()=>button.setAttribute('aria-expanded',String(menu.matches(':popover-open'))));
    $$('button',menu).forEach(action=>action.addEventListener('click',()=>menu.hidePopover()));
  });
}

function compactQueueRows(jobs,group='none'){
  if(!jobs.length)return `<div class="empty">${icons.empty}<h3>还没有剪辑任务</h3><p>点击右上角「添加任务」，开始剪辑第一段素材。</p></div>`;
  const groupKey=job=>group==='status'?(labels[job.status]||job.status):group==='date'?(job.created_at&&!Number.isNaN(new Date(job.created_at).getTime())?new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'long',day:'numeric'}).format(new Date(job.created_at)):'日期未知'):'';
  return `<div class="queue-table-wrap"><table class="queue-table"><colgroup><col class="queue-name-col"><col class="queue-status-col"><col class="queue-progress-col"><col class="queue-time-col"><col class="queue-actions-col"></colgroup><thead><tr><th scope="col">任务 <span class="queue-total">${jobs.length}</span></th><th scope="col">状态</th><th scope="col">剪辑进度</th><th scope="col">更新时间</th><th scope="col" class="queue-actions-heading">操作</th></tr></thead><tbody>${jobs.map((j,index)=>{
    const id=escapeHtml(j.id),title=escapeHtml(j.title),percent=Math.round(Math.max(0,Math.min(100,Number(j.progress)||0)));
    const versionSuffix=j.pipeline_version==='direct_publish'?' · AI直发':j.pipeline_version==='draft_clean'?' · 去杂底稿':j.pipeline_version==='clean_cut'?' · 纯净粗剪':j.pipeline_version==='pro_cut'?' · 爆款精剪':j.pipeline_version==='v2'?' · V2':j.pipeline_version==='v3'?' · V3':'';
    const type=(j.job_type==='timeline'?'剪映草稿':j.job_type==='remix'?'成片重组':'直播素材')+versionSuffix;
    const source=String(j.source_path||'').split(/[\\/]/).pop()||'未指定素材';
    const progressText=j.status==='completed'?(j.pipeline_version==='draft_clean'?'剪映草稿已生成':'成片已生成'):j.status==='failed'?'剪辑中断':j.status==='cancelled'?'已停止':j.status==='queued'?'等待开始':j.current_stage?jobStageLabel(j,j.current_stage):'等待处理';
    const key=groupKey(j),heading=key&&(index===0||groupKey(jobs[index-1])!==key)?`<tr class="queue-group-row"><td colspan="5">${escapeHtml(key)}<span>本页 ${jobs.filter(job=>groupKey(job)===key).length} 个任务</span></td></tr>`:'';
    return `${heading}<tr class="queue-row ${escapeHtml(j.status)}"><td><div class="queue-job"><span class="queue-job-icon">${icons.video}</span><div class="queue-job-text"><button class="queue-title" data-open-job="${id}" title="${title}">${title}</button><div class="queue-job-meta"><span>${type}</span><span class="queue-source" title="${escapeHtml(j.source_path||'')}">${escapeHtml(source)}</span>${j.target_seconds&&j.job_type!=='remix'&&!['clean_cut','draft_clean'].includes(j.pipeline_version)?`<span class="queue-target">${escapeHtml(j.target_seconds)}s</span>`:''}</div></div></div></td><td>${statusCell(j)}</td><td><div class="queue-progress"><span>${escapeHtml(progressText)}</span>${['running','waiting_input'].includes(j.status)?`<b>${percent}%</b><div class="progress-line" role="progressbar" aria-label="${title}剪辑进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><i style="width:${percent}%"></i></div>`:''}</div></td><td><time class="queue-updated">${formatTime(j.updated_at)}</time></td><td><div class="queue-row-actions"><button class="link-button" data-open-job="${id}">详情</button><button class="queue-more" data-queue-menu="queueActions${index}" aria-label="${title}的更多操作" aria-expanded="false" aria-controls="queueActions${index}"><svg viewBox="0 0 24 24"><circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/></svg></button></div><div id="queueActions${index}" class="queue-action-menu" popover="auto" aria-label="${title}的操作">${j.status==='completed'&&j.deliverables?.exists?`<button data-open-folder="${id}">${icons.folder}打开成片文件夹</button>`:''}<button data-restart-job="${id}" data-job-title="${title}"><svg viewBox="0 0 24 24"><path d="M4 5v6h6M4 11a8 8 0 1 1 2 7"/></svg>重置任务</button><button class="text-danger" data-delete-job="${id}" data-job-title="${title}"><svg viewBox="0 0 24 24"><path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7M14 10v7"/></svg>删除任务</button></div></td></tr>`;
  }).join('')}</tbody></table></div>`;
}

function viralDnaSummary(reference){
  const dna=reference.dna||{};
  const hook=dna.hook||{};
  const distribution=dna.content_distribution||{};
  const distributionText=Object.entries(distribution)
    .sort((a,b)=>b[1]-a[1]).slice(0,3)
    .map(([name,value])=>`${escapeHtml(name)} ${Math.round(Number(value)*100)}%`).join(' · ');
  if(!reference.dna)return '<span class="muted">等待解析</span>';
  return `<div class="viral-dna"><b>${escapeHtml(dna.primary_focus||'综合表达')}</b><small>钩子：${escapeHtml(hook.mechanism||'未识别')} · ${distributionText||'暂无内容分布'}</small></div>`;
}

async function renderViralV2(){
  setCrumb('爆款学习剪辑');loading();
  const [data,jobsData]=await Promise.all([
    api('/api/viral-v2/references'),
    api('/api/viral-v2/jobs'),
  ]);
  const readyReferences=(data.references||[]).filter(item=>item.status==='ready');
  const rows=(data.references||[]).map(item=>`<tr>
    <td><div class="job-name"><span class="job-thumb">${icons.file}</span><div><b>${escapeHtml(item.title)}</b><small>${item.duration_seconds?`${Number(item.duration_seconds).toFixed(0)}秒 · `:''}${item.likes!=null?`${Number(item.likes).toLocaleString()}赞 · `:''}${formatTime(item.created_at)}</small></div></div></td>
    <td>${viralDnaSummary(item)}</td>
    <td>${status(item.status)}</td>
    <td><div class="job-row-actions"><button class="link-button" data-analyze-viral="${escapeHtml(item.id)}">重新解析</button><button class="link-button text-danger" data-delete-viral="${escapeHtml(item.id)}">删除</button></div></td>
  </tr>`).join('');
  const jobRows=(jobsData.jobs||[]).map(job=>`<tr>
    <td><div class="job-name"><span class="job-thumb">${icons.video}</span><div><b>${escapeHtml(job.title)}</b><small>${escapeHtml(job.source_path||'文本素材')} · ${escapeHtml(job.target_seconds)} 秒</small></div></div></td>
    <td>${(job.references||[]).map(ref=>`<span class="viral-reference-tag">${escapeHtml(ref.title)}</span>`).join('')||'<span class="muted">自由模式</span>'}</td>
    <td>${escapeHtml({replicate:'强仿结构',hybrid:'融合学习',free:'自由剪辑'}[job.reference_mode]||job.reference_mode)}</td>
    <td>${status(job.status)}</td>
  </tr>`).join('');
  const referenceChoices=readyReferences.map((item,index)=>`<label class="viral-reference-choice">
    <input type="checkbox" name="reference_ids" value="${escapeHtml(item.id)}" ${index<3?'checked':''}>
    <div><b>${escapeHtml(item.title)}</b>${viralDnaSummary(item)}${item.likes!=null?`<small>${Number(item.likes).toLocaleString()} 赞</small>`:''}</div>
  </label>`).join('');
  app.innerHTML=`<div class="hero"><div><span class="eyebrow">VIRAL REFERENCE PIPELINE V2</span><h1>爆款学习剪辑</h1><p>独立于现有 S1–S5。样本、分析结果和 V2 任务均保存到独立数据库与目录。</p></div><button class="button primary" id="viralNewJob">新建 V2 剪辑任务</button></div>
  <div class="stat-grid"><div class="stat-card"><span>爆款样本</span><strong>${data.total||0}</strong><small>仅收录真实爆款正样本</small></div><div class="stat-card"><span>已生成 DNA</span><strong>${data.ready||0}</strong><small>解析版本 ${escapeHtml(data.analyzer_version||'')}</small></div><div class="stat-card"><span>旧流程影响</span><strong>0</strong><small>不写入旧 jobs / stages</small></div></div>
  <div class="panel" id="viralJobPanel"><div class="panel-head"><div><h2>新建 V2 剪辑任务</h2><p>在这里选择本次剪辑要学习的爆款样本；选择仅对当前任务生效</p></div></div>
    <form id="viralJobForm" class="form-grid viral-job-form">
      <label class="field"><span>任务名称</span><input name="title" required maxlength="160" placeholder="例如：针织衫爆款学习 01"></label>
      <label class="field"><span>目标时长</span><input name="target_seconds" value="70-120" required placeholder="例如 70-120"></label>
      <label class="field full"><span>直播素材</span><div class="viral-source-row"><input name="source_path" required placeholder="选择视频或粘贴绝对路径"><button class="button ghost" type="button" id="viralPickSource">浏览</button></div></label>
      <label class="field full"><span>学习方式</span><select name="reference_mode" id="viralReferenceMode"><option value="hybrid" selected>融合学习：综合多条样本，避免照搬单条结构</option><option value="replicate">强仿结构：优先复刻所选样本的节奏与重心</option><option value="free">自由剪辑：本次不使用爆款样本</option></select></label>
      <div class="field full"><div class="viral-picker-head"><span>选择爆款学习样本</span><div><button class="link-button" type="button" id="viralSelectAll">全选</button><button class="link-button" type="button" id="viralSelectNone">取消全选</button></div></div>
        <div class="viral-reference-picker" id="viralReferencePicker">${referenceChoices||'<div class="empty"><p>还没有可用样本，请先在下方导入并解析爆款文本。</p></div>'}</div>
        <small id="viralSelectedCount">已选择 ${Math.min(3,readyReferences.length)} 条</small>
      </div>
      <p class="form-error full" id="viralJobError" role="alert"></p>
      <div class="form-actions full"><button class="button primary" id="viralCreateJob" type="submit" ${readyReferences.length?'':'disabled'}>保存 V2 剪辑任务</button></div>
    </form>
  </div>
  <div class="panel"><div class="panel-head"><div><h2>V2 剪辑任务</h2><p>${jobsData.total||0} 个任务；样本选择会随任务永久保存</p></div></div>${jobRows?`<table class="jobs-table"><thead><tr><th>任务</th><th>学习样本</th><th>方式</th><th>状态</th></tr></thead><tbody>${jobRows}</tbody></table>`:`<div class="empty"><h3>还没有 V2 任务</h3><p>选择素材和爆款样本后保存第一个任务。</p></div>`}</div>
  <div class="panel"><div class="panel-head"><div><h2>导入爆款文本</h2><p>第一阶段使用本地基线解析，不消耗 Token；后续可用强模型重新解析同一条样本。</p></div></div>
    <form id="viralReferenceForm" class="form-grid">
      <label class="field"><span>样本名称</span><input name="title" required maxlength="160" placeholder="例如：上身效果型爆款 01"></label>
      <label class="field"><span>点赞量</span><input name="likes" type="number" min="0" placeholder="可选"></label>
      <label class="field"><span>视频时长（秒）</span><input name="duration_seconds" type="number" min="1" step="0.1" placeholder="例如 92"></label>
      <label class="field"><span>发布时间</span><input name="published_at" type="date"></label>
      <label class="field full"><span>爆款视频文本</span><textarea name="transcript" required rows="9" placeholder="粘贴视频完整口播文本，至少20个字符"></textarea></label>
      <div class="form-actions full"><button class="button primary" type="submit">保存并解析</button></div>
    </form>
  </div>
  <div class="panel"><div class="panel-head"><div><h2>爆款样本库</h2><p>${data.total||0} 条样本；每条只解析一次并缓存结构 DNA</p></div></div>${rows?`<table class="jobs-table"><thead><tr><th>样本</th><th>结构 DNA</th><th>状态</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table>`:`<div class="empty">${icons.empty}<h3>还没有爆款样本</h3><p>先粘贴一条真实爆款视频的完整文本。</p></div>`}</div>`;
  const updateSelection=()=>{
    const mode=$('#viralReferenceMode')?.value;
    const boxes=$$('#viralReferencePicker input[type="checkbox"]');
    boxes.forEach(box=>box.disabled=mode==='free');
    const count=mode==='free'?0:boxes.filter(box=>box.checked).length;
    const submit=$('#viralCreateJob');if(submit)submit.disabled=mode!=='free'&&!readyReferences.length;
    const label=$('#viralSelectedCount');if(label)label.textContent=mode==='free'?'自由剪辑模式不使用样本':`已选择 ${count} 条`;
  };
  $('#viralNewJob')?.addEventListener('click',()=>$('#viralJobPanel')?.scrollIntoView({behavior:'smooth',block:'start'}));
  $('#viralPickSource')?.addEventListener('click',async()=>{try{const result=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'video'})});if(!result.cancelled)$('#viralJobForm [name="source_path"]').value=result.path}catch(err){toast(err.message)}});
  $('#viralReferenceMode')?.addEventListener('change',updateSelection);
  $('#viralReferencePicker')?.addEventListener('change',updateSelection);
  $('#viralSelectAll')?.addEventListener('click',()=>{$$('#viralReferencePicker input[type="checkbox"]').forEach(box=>box.checked=true);updateSelection()});
  $('#viralSelectNone')?.addEventListener('click',()=>{$$('#viralReferencePicker input[type="checkbox"]').forEach(box=>box.checked=false);updateSelection()});
  $('#viralJobForm')?.addEventListener('submit',async event=>{
    event.preventDefault();const form=new FormData(event.currentTarget);const mode=form.get('reference_mode');
    const reference_ids=mode==='free'?[]:form.getAll('reference_ids');
    const error=$('#viralJobError');error.textContent='';
    if(mode!=='free'&&!reference_ids.length){error.textContent='请至少选择一个爆款学习样本';return}
    const payload={title:form.get('title'),source_path:form.get('source_path'),target_seconds:form.get('target_seconds'),reference_mode:mode,reference_ids};
    try{await api('/api/viral-v2/jobs',{method:'POST',body:JSON.stringify(payload)});toast(`V2 任务已保存，使用 ${reference_ids.length} 条样本`);await renderViralV2()}catch(err){error.textContent=err.message}
  });
  updateSelection();
  $('#viralReferenceForm')?.addEventListener('submit',async event=>{
    event.preventDefault();const form=new FormData(event.currentTarget);
    const payload={title:form.get('title'),transcript:form.get('transcript'),likes:form.get('likes'),duration_seconds:form.get('duration_seconds'),published_at:form.get('published_at'),analyze:true};
    try{await api('/api/viral-v2/references',{method:'POST',body:JSON.stringify(payload)});toast('爆款样本已保存并解析');await renderViralV2()}catch(err){toast(err.message)}
  });
  $$('[data-analyze-viral]').forEach(button=>button.addEventListener('click',async()=>{
    try{await api(`/api/viral-v2/references/${button.dataset.analyzeViral}/analyze`,{method:'POST',body:'{}'});toast('结构 DNA 已更新');await renderViralV2()}catch(err){toast(err.message)}
  }));
  $$('[data-delete-viral]').forEach(button=>button.addEventListener('click',async()=>{
    if(!confirm('删除这条爆款样本及其分析结果？'))return;
    try{await api(`/api/viral-v2/references/${button.dataset.deleteViral}`,{method:'DELETE'});toast('样本已删除');await renderViralV2()}catch(err){toast(err.message)}
  }));
}

async function renderJianyingDrafts(force=false){
  setCrumb('剪映草稿');
  if(force||!state.jianying){
    loading();
    if(state.jianyingAbort)state.jianyingAbort.abort();
    const controller=new AbortController();state.jianyingAbort=controller;
    const timeout=setTimeout(()=>controller.abort(),120000);
    try{
      state.jianying=await api('/api/jianying/drafts',{signal:controller.signal});
    }catch(err){
      // 切走页面导致的取消不算错误，也不要回写覆盖当前页面。
      if(controller.signal.aborted&&location.hash!=='#/jianying')return;
      throw err;
    }finally{
      clearTimeout(timeout);
      if(state.jianyingAbort===controller)state.jianyingAbort=null;
    }
  }
  const data=state.jianying;
  const drafts=data.drafts||[],defaults=data.defaults||{};
  const prefs=state.draftLibrary;
  const supported=data.pipeline_versions||['direct_publish','draft_clean','v1'];
  const defaultVer=data.default_pipeline_version||'direct_publish';
  if(!supported.includes(prefs.pipelineVersion))prefs.pipelineVersion=supported.includes(defaultVer)?defaultVer:supported[0]||'v1';
  const foldersOf=target=>Array.isArray(target?.folders)?target.folders:[];
  if(prefs.folder&&prefs.folder!=='__none__'&&!foldersOf(data).includes(prefs.folder))prefs.folder='';
  const primaryVersions=['direct_publish','draft_clean'];
  const legacyVersions=['v1','pro_cut','clean_cut','v2','v3'];
  const pickerLabels={direct_publish:'AI 直发成片',draft_clean:'AI 去杂底稿',v1:'V1 经典',pro_cut:'爆款精剪',clean_cut:'纯净粗剪',v2:'V2 编排',v3:'V3 逐句'};
  const isLegacySelected=legacyVersions.includes(prefs.pipelineVersion);
  const legacyButtonLabel=isLegacySelected?`旧版 · ${pickerLabels[prefs.pipelineVersion]} ▾`:'旧版链路 ▾';
  const picker=`<div class="pipeline-version-picker" role="group" aria-label="本次剪辑版本">${primaryVersions.map(version=>`<button type="button" data-pipeline-version="${version}" aria-pressed="${prefs.pipelineVersion===version}" ${supported.includes(version)?'':'disabled'}>${pickerLabels[version]}</button>`).join('')}<button type="button" class="pipeline-legacy-trigger" id="draftLegacyVersionButton" aria-pressed="${isLegacySelected}" aria-expanded="false" aria-controls="draftLegacyVersionMenu" aria-haspopup="menu">${legacyButtonLabel}</button></div><div id="draftLegacyVersionMenu" class="queue-action-menu pipeline-legacy-menu" popover="auto" role="menu" aria-label="旧版剪辑链路">${legacyVersions.map(version=>`<button type="button" role="menuitemradio" data-pipeline-version="${version}" aria-checked="${prefs.pipelineVersion===version}" ${supported.includes(version)?'':'disabled'}>${pickerLabels[version]}</button>`).join('')}</div>`;
  const folderControl=`<button type="button" class="button ghost draft-folder-button" id="draftFolderButton" aria-expanded="false" aria-controls="draftFolderMenu" aria-haspopup="menu" title="按文件夹筛选草稿">${icons.folder}<span id="draftFolderLabel">文件夹</span></button><div id="draftFolderMenu" class="queue-action-menu draft-folder-menu" popover="auto" role="menu" aria-label="按文件夹筛选草稿"></div>`;
  app.innerHTML=`<div class="compact-library-toolbar"><button class="icon-button compact-menu" id="draftMenu" aria-label="打开导航"><svg viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></svg></button><div class="all-drafts">全部草稿 <span id="draftResultCount" role="status"></span></div><div class="draft-library-actions">${folderControl}${picker}<label class="library-search"><svg viewBox="0 0 24 24"><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/></svg><input id="draftSearch" aria-label="搜索草稿" placeholder="搜索草稿…" value="${escapeHtml(prefs.query)}" type="search"></label><button type="button" class="button ghost draft-refresh" data-refresh-jianying title="重新加载本机剪映草稿"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M6.1 7a7 7 0 0 1 11.6-1L20 9M4 15l2.3 3A7 7 0 0 0 17.9 17"/></svg><span>刷新草稿</span></button></div></div><div id="draftResults"></div>`;
  const paintFolderMenu=()=>{
    const list=foldersOf(data);
    $('#draftFolderLabel').textContent=prefs.folder===''?'文件夹':prefs.folder==='__none__'?'未分类':prefs.folder;
    $('#draftFolderMenu').innerHTML=`<button type="button" role="menuitemradio" aria-checked="${prefs.folder===''}" data-draft-folder="">全部草稿</button><button type="button" role="menuitemradio" aria-checked="${prefs.folder==='__none__'}" data-draft-folder="__none__">未分类</button>`+list.map(name=>`<button type="button" role="menuitemradio" aria-checked="${prefs.folder===name}" data-draft-folder="${escapeHtml(name)}">${escapeHtml(name)}</button>`).join('');
    $$('[data-draft-folder]').forEach(button=>button.addEventListener('click',()=>{
      prefs.folder=button.dataset.draftFolder;
      const menu=$('#draftFolderMenu');
      if(menu.matches(':popover-open'))menu.hidePopover();
      paintFolderMenu();draw();
    }));
  };
  const draftCardInfo=draft=>{
    const timeline=draft.recommended_timeline;
    const editCount=Math.max(0,Number(draft.edit_count)||0);
    const seconds=Math.max(0,Math.floor(Number(timeline?.timeline_duration)||0));
    const note=String(draft.note||'');
    const suggestedTitle=suggestedTitleForDraft(draft,prefs.pipelineVersion);
    return [`已剪辑 ${editCount} 次（按成功产出累计）`,timeline?`最长时间线：${timeline.name||timeline.title||'时间线'} · ${durationText(seconds)}`:draft.timeline_error||'未发现有效时间线',`成片名称：${suggestedTitle}`,draft.folder?`文件夹：${draft.folder}`:'',note?`备注：${note}`:'',draft.modified_at?`更新：${formatTime(draft.modified_at)}`:''].filter(Boolean).join('\n');
  };
  const syncDraftCardTitles=()=>{
    $$('[data-draft-card]').forEach(card=>{
      const draft=drafts.find(item=>item.id===card.dataset.draftCard);
      if(draft)card.title=draftCardInfo(draft);
    });
  };
  const draw=()=>{
    const keyword=prefs.query.trim().toLocaleLowerCase();
    const folderMatch=draft=>prefs.folder===''?true:prefs.folder==='__none__'?!draft.folder:draft.folder===prefs.folder;
    const visible=drafts.filter(d=>`${d.name} ${suggestedTitleForDraft(d,prefs.pipelineVersion)}`.toLocaleLowerCase().includes(keyword)&&folderMatch(d)).sort((a,b)=>new Date(b.modified_at||0)-new Date(a.modified_at||0));
    const filtered=prefs.query.trim()||prefs.folder!=='';
    const cards=visible.map(draft=>{
      const timeline=draft.recommended_timeline;
      const activeCount=Number(draft.active_job_count||0);
      const editCount=Math.max(0,Number(draft.edit_count)||0);
      const seconds=Math.max(0,Math.floor(Number(timeline?.timeline_duration)||0));
      const clock=`${Math.floor(seconds/60).toString().padStart(2,'0')}:${(seconds%60).toString().padStart(2,'0')}`;
      const note=String(draft.note||'');
      const info=draftCardInfo(draft);
      const noteBadge=note?`<span class="draft-note" title="${escapeHtml(note)}">${escapeHtml(note)}</span>`:'';
      const unavailableLabel=/时间线为空|没有任何片段|没有找到视频轨道/.test(draft.timeline_error||'')?'无视频片段':'读取失败';
      const stateBadge=activeCount?`<span class="draft-state busy${note?' shifted':''}">剪辑中 · ${activeCount}</span>`:!timeline?`<span class="draft-state unavailable${note?' shifted':''}" title="${escapeHtml(draft.timeline_error||'未发现可剪辑的时间线')}">${unavailableLabel}</span>`:'';
      const folderTag=draft.folder?`<span class="draft-folder-tag" title="文件夹：${escapeHtml(draft.folder)}">${icons.folder}${escapeHtml(draft.folder)}</span>`:'';
      return `<article class="compact-draft" data-draft-card="${escapeHtml(draft.id)}" title="${escapeHtml(info)}"><div class="compact-cover">${noteBadge}<div class="draft-placeholder">${icons.video}</div>${draft.cover_url?`<img loading="lazy" decoding="async" src="${escapeHtml(draft.cover_url)}" alt="${escapeHtml(draft.name)}封面">`:''}${stateBadge}<button type="button" class="draft-edit" data-edit-jianying="${escapeHtml(draft.id)}" ${timeline?'':'disabled'} aria-label="剪辑 ${escapeHtml(draft.name)}"><span>${timeline?'开始剪辑':'无法剪辑'}</span></button></div><h2 title="${escapeHtml(draft.name)}">${escapeHtml(draft.name)}</h2><div class="compact-draft-meta"><span>${timeline?clock:'无法读取'}</span><span class="draft-edit-count" title="按成功产出累计；重新生成成片也计入次数">已剪辑 ${editCount} 次</span>${folderTag}</div></article>`;
    }).join('');
    $('#draftResultCount').textContent=filtered?`${visible.length} / ${drafts.length}`:String(drafts.length);
    $('#draftResults').innerHTML=visible.length?`<div class="compact-draft-grid">${cards}</div>`:`<div class="empty">${icons.empty}<h3>${drafts.length?'没有匹配的草稿':'还没有剪映草稿'}</h3><p>${drafts.length?'试试其他关键词或文件夹。':'在剪映专业版保存草稿后，点击右上角「刷新草稿」。'}</p>${filtered?'<button class="button ghost" id="clearDraftFilters">清除筛选</button>':''}</div>`;
    $$('.compact-cover img').forEach(img=>img.addEventListener('error',()=>img.remove(),{once:true}));
    $('#clearDraftFilters')?.addEventListener('click',()=>{prefs.query='';prefs.folder='';$('#draftSearch').value='';paintFolderMenu();draw()});
    $$('[data-edit-jianying]').forEach(button=>button.addEventListener('click',()=>{
      const draft=drafts.find(item=>item.id===button.dataset.editJianying);
      if(draft)enqueueJianyingDraft(draft,defaults,button);
    }));
    $$('[data-draft-card]').forEach(card=>card.addEventListener('contextmenu',event=>{
      event.preventDefault();
      const draft=drafts.find(item=>item.id===card.dataset.draftCard);
      if(draft)openDraftContextMenu(draft,foldersOf(data),{x:event.clientX,y:event.clientY},payload=>saveDraftLibrary(draft,payload));
    }));
  };
  const saveDraftLibrary=async(draft,payload)=>{
    const result=await api(`/api/jianying/drafts/${encodeURIComponent(draft.id)}`,{method:'PUT',body:JSON.stringify(payload)});
    draft.folder=result.folder||'';draft.note=result.note||'';
    if(Array.isArray(result.folders))data.folders=result.folders;
    if(prefs.folder&&prefs.folder!=='__none__'&&!foldersOf(data).includes(prefs.folder))prefs.folder='';
    paintFolderMenu();draw();
    toast(draft.folder?`已加入文件夹「${draft.folder}」`:'草稿整理已保存');
  };
  $('#draftSearch').addEventListener('input',e=>{prefs.query=e.target.value;draw()});
  const descriptions={direct_publish:"AI 直发成片（目标 95–130s，硬下限 ≥90s）：音频缓存转写 → 文案与字幕校对 → 视觉巡检静音垫镜 → 发布质检门；绿灯直出 MP4 + 剪映草稿，黄灯落草稿供复核",draft_clean:"AI 去杂底稿：音频缓存转写 → AI 语义去杂 → 直写剪映可编辑底稿（快速出稿）",v1:"原有流程，保留句单元和时长约束",pro_cut:"爆款精剪：三洗漏斗（全文粗捞→导演重排→观众终审）、共享缓存与防撞车（默认 55–120s 弹性上限，不硬凑）与去重配乐后处理",v2:"完整表达整理、编排和独立验收",v3:"逐子句精选，时长为软目标",clean_cut:"纯净粗剪：零 AI 去杂，复用 S1/S2 规则直出合片 + SRT 字幕 + TXT 文案"};
  const legacyBtn=$('#draftLegacyVersionButton'),legacyMenu=$('#draftLegacyVersionMenu');
  const syncDraftVersionUi=()=>{
    const isLegacy=legacyVersions.includes(prefs.pipelineVersion);
    $$('[data-pipeline-version]').forEach(item=>{
      const active=item.dataset.pipelineVersion===prefs.pipelineVersion;
      if(item.getAttribute('role')==='menuitemradio')item.setAttribute('aria-checked',String(active));
      else item.setAttribute('aria-pressed',String(active));
    });
    if(legacyBtn){
      legacyBtn.setAttribute('aria-pressed',String(isLegacy));
      legacyBtn.textContent=isLegacy?`旧版 · ${pickerLabels[prefs.pipelineVersion]} ▾`:'旧版链路 ▾';
    }
  };
  $$('[data-pipeline-version]').forEach(button=>button.title=supported.includes(button.dataset.pipelineVersion)?descriptions[button.dataset.pipelineVersion]:"后台尚未支持此版本，请重启后台");
  $$('[data-pipeline-version]').forEach(button=>button.addEventListener('click',()=>{
    prefs.pipelineVersion=button.dataset.pipelineVersion;
    if(legacyMenu&&legacyMenu.matches(':popover-open'))legacyMenu.hidePopover();
    syncDraftVersionUi();
    syncDraftCardTitles();
  }));
  if(legacyBtn&&legacyMenu){
    legacyBtn.addEventListener('click',()=>{
      if(legacyMenu.matches(':popover-open')){legacyMenu.hidePopover();return;}
      legacyMenu.showPopover();
      const rect=legacyBtn.getBoundingClientRect(),height=legacyMenu.offsetHeight;
      legacyMenu.style.left=`${Math.max(8,Math.min(innerWidth-legacyMenu.offsetWidth-8,rect.right-legacyMenu.offsetWidth))}px`;
      legacyMenu.style.top=`${rect.bottom+height+8>innerHeight?Math.max(8,rect.top-height-6):rect.bottom+6}px`;
    });
    legacyMenu.addEventListener('toggle',()=>legacyBtn.setAttribute('aria-expanded',String(legacyMenu.matches(':popover-open'))));
  }
  paintFolderMenu();
  const folderButton=$('#draftFolderButton'),folderMenu=$('#draftFolderMenu');
  folderButton.addEventListener('click',()=>{
    if(folderMenu.matches(':popover-open')){folderMenu.hidePopover();return;}
    folderMenu.showPopover();
    const rect=folderButton.getBoundingClientRect(),height=folderMenu.offsetHeight;
    folderMenu.style.left=`${Math.max(8,Math.min(innerWidth-folderMenu.offsetWidth-8,rect.right-folderMenu.offsetWidth))}px`;
    folderMenu.style.top=`${rect.bottom+height+8>innerHeight?Math.max(8,rect.top-height-6):rect.bottom+6}px`;
  });
  folderMenu.addEventListener('toggle',()=>folderButton.setAttribute('aria-expanded',String(folderMenu.matches(':popover-open'))));
  $('#draftMenu').addEventListener('click',()=>$('.sidebar').classList.toggle('open'));
  $('[data-refresh-jianying]').addEventListener('click',async()=>{
    try{await renderJianyingDrafts(true)}catch(err){
      if(location.hash==='#/jianying'){await renderJianyingDrafts();toast(err.message)}
    }
  });
  draw();
}

function closeDraftContextMenu(){document.querySelectorAll('.draft-context-layer').forEach(layer=>layer.remove());}

function openDraftContextMenu(draft,folders,point,onSaved){
  closeDraftContextMenu();
  let selected=draft.folder||'';
  const folderList=[...folders];
  const layer=document.createElement('div');
  layer.className='draft-context-layer';
  layer.innerHTML=`<div class="draft-context-backdrop" data-context-backdrop></div>
    <div class="draft-context-menu" role="dialog" aria-modal="true" aria-label="${escapeHtml(draft.name)} 整理">
      <header class="draft-context-head"><b title="${escapeHtml(draft.name)}">${escapeHtml(draft.name)}</b><small>右键整理草稿</small></header>
      <section class="draft-context-section">
        <span class="draft-context-label">加入文件夹</span>
        <div class="draft-folder-choices" role="radiogroup" aria-label="选择文件夹"></div>
        <div class="draft-folder-new">
          <input type="text" class="draft-new-folder" maxlength="40" placeholder="新建文件夹名称" aria-label="新建文件夹名称">
          <button type="button" class="button ghost" data-create-folder>新建</button>
        </div>
      </section>
      <section class="draft-context-section">
        <label class="draft-context-label" for="draftNoteInput">备注</label>
        <textarea id="draftNoteInput" class="draft-note-input" maxlength="60" placeholder="显示在封面左上角">${escapeHtml(draft.note||'')}</textarea>
      </section>
      <div class="draft-context-actions">
        <button type="button" class="button ghost" data-context-cancel>取消</button>
        <button type="button" class="button primary" data-context-save>保存</button>
      </div>
    </div>`;
  document.body.appendChild(layer);

  const panel=layer.querySelector('.draft-context-menu'),choices=layer.querySelector('.draft-folder-choices'),newFolder=layer.querySelector('.draft-new-folder'),note=layer.querySelector('.draft-note-input');
  const paintChoices=()=>{
    choices.innerHTML=[`<button type="button" class="draft-folder-choice${selected===''?' selected':''}" data-folder="">不加入</button>`].concat(folderList.map(name=>`<button type="button" class="draft-folder-choice${selected===name?' selected':''}" data-folder="${escapeHtml(name)}">${escapeHtml(name)}</button>`)).join('');
    $$('.draft-folder-choice',choices).forEach(button=>button.addEventListener('click',()=>{selected=button.dataset.folder;paintChoices();}));
  };
  paintChoices();
  const close=()=>{document.removeEventListener('keydown',onKey);closeDraftContextMenu();};
  const onKey=event=>{if(event.key==='Escape')close();};
  document.addEventListener('keydown',onKey);

  let left=Math.max(10,Math.min(innerWidth-panel.offsetWidth-10,point.x)),top=Math.max(10,Math.min(innerHeight-panel.offsetHeight-10,point.y));
  panel.style.left=`${left}px`;panel.style.top=`${top}px`;

  layer.querySelector('[data-context-backdrop]').addEventListener('click',close);
  layer.querySelector('[data-context-cancel]').addEventListener('click',close);
  layer.querySelector('[data-create-folder]').addEventListener('click',()=>{
    const name=newFolder.value.trim();
    if(!name){newFolder.focus();return;}
    if(!folderList.some(item=>item.toLowerCase()===name.toLowerCase()))folderList.push(name);
    selected=name;newFolder.value='';paintChoices();
  });
  newFolder.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();layer.querySelector('[data-create-folder]').click();}});
  layer.querySelector('[data-context-save]').addEventListener('click',async event=>{
    const button=event.currentTarget;button.disabled=true;button.textContent='保存中…';
    try{await onSaved({folder:selected,note:note.value.trim()});close();}
    catch(err){button.disabled=false;button.textContent='保存';toast(err.message);}
  });
  newFolder.focus();
}

const DRAFT_VERSION_SUFFIXES={v1:'V1',pro_cut:'爆款精剪',draft_clean:'去杂底稿',direct_publish:'AI直发'};
function draftVersionSuffix(version){
  const key=String(version||'').trim().toLowerCase().replace(/^pro-cut$/,'pro_cut').replace(/^draft-clean$/,'draft_clean').replace(/^direct-publish$/,'direct_publish');
  return DRAFT_VERSION_SUFFIXES[key]||'';
}
function stripDraftVersionSuffix(title){
  let current=String(title||'').trim();
  while(current){
    const next=current.replace(/(?:[-_\s]*)(?:v1|爆款精剪|去杂底稿|ai直发)(?:-\d+)?$/i,'').replace(/[-_\s]+$/,'');
    if(!next||next===current)break;
    current=next;
  }
  return current;
}
function applyDraftVersionSuffix(title,version,{replaceUnversioned=false}={}){
  const text=String(title||'').trim();
  if(!text)return '';
  const suffix=draftVersionSuffix(version);
  if(!suffix)return replaceUnversioned?stripDraftVersionSuffix(text):text;
  const targetMap={V1:/(?:[-_\s]*)v1(?:-\d+)?$/i,'爆款精剪':/(?:[-_\s]*)爆款精剪(?:-\d+)?$/,'去杂底稿':/(?:[-_\s]*)去杂底稿(?:-\d+)?$/,'AI直发':/(?:[-_\s]*)ai直发(?:-\d+)?$/i};
  const targetRe=targetMap[suffix];
  if(targetRe&&targetRe.test(text)){
    const prefix=text.replace(targetRe,'').replace(/[-_\s]+$/,'');
    if(!prefix||stripDraftVersionSuffix(prefix)===prefix)return text;
  }
  const base=stripDraftVersionSuffix(text).replace(/[-_\s]+$/,'');
  return base?`${base}-${suffix}`:`${text}-${suffix}`;
}
function draftVersionSlot(version){return draftVersionSuffix(version)||'__default__';}
function suggestedTitleForDraft(draft,version){
  if(!draft)return '';
  if(draft.suggested_titles&&typeof draft.suggested_titles==='object'){
    if(draft.suggested_titles[version])return draft.suggested_titles[version];
    const slotKey=draftVersionSlot(version);
    if(draft.suggested_titles[slotKey])return draft.suggested_titles[slotKey];
  }
  const base=draft._baseSuggestedTitle??stripDraftVersionSuffix(draft.suggested_title||draft.name||'');
  return applyDraftVersionSuffix(base,version,{replaceUnversioned:true});
}
function advanceDraftSuggestedTitle(draft,version,usedTitle){
  if(!draft)return;
  if(!draft._baseSuggestedTitle)draft._baseSuggestedTitle=stripDraftVersionSuffix(draft.suggested_title||draft.name||'');
  const next=nextSuggestedTitle(usedTitle||suggestedTitleForDraft(draft,version));
  if(!draft.suggested_titles||typeof draft.suggested_titles!=='object')draft.suggested_titles={};
  const slot=draftVersionSlot(version);
  draft.suggested_titles[version]=next;
  if(slot==='__default__'){
    for(const ver of ['v2','v3','clean_cut'])draft.suggested_titles[ver]=next;
  }
  draft.suggested_title=suggestedTitleForDraft(draft,state.draftLibrary.pipelineVersion||'v1');
}
function nextSuggestedTitle(title){const match=String(title).match(/-(\d+)$/);return match?`${title.slice(0,-match[0].length)}-${Number(match[1])+1}`:`${title}-1`;}
async function enqueueJianyingDraft(draft,defaults,button){
  const pipelineVersion=state.draftLibrary.pipelineVersion||'direct_publish';
  const isNoTarget=['clean_cut','draft_clean'].includes(pipelineVersion);
  const isMergeOnly=['clean_cut','draft_clean','direct_publish'].includes(pipelineVersion);
  const timeline=draft.recommended_timeline;
  if(!timeline)return;
  button.disabled=true;button.classList.add('is-queuing');button.innerHTML='<span>加入中…</span>';
  try{
    const targetMin=pipelineVersion==='direct_publish'?95:(pipelineVersion==='pro_cut'?55:(defaults.target_min||120));
    const targetMax=pipelineVersion==='direct_publish'?130:(pipelineVersion==='pro_cut'?120:(defaults.target_max||180));
    const submittedTitle=suggestedTitleForDraft(draft,pipelineVersion);
    const body={job_type:'timeline',pipeline_version:pipelineVersion,draft_path:timeline.path,title:submittedTitle,draft_name:draft.name,auto_title:true,product_name:'',export_mode:isMergeOnly?'merge':(defaults.export_mode||'segments'),export_dir:defaults.export_dir||''};
    if(!isNoTarget){body.target_min=targetMin;body.target_max=targetMax;}
    const job=await api('/api/jobs',{method:'POST',body:JSON.stringify(body)});
    draft.active_job_count=Number(draft.active_job_count||0)+1;
    advanceDraftSuggestedTitle(draft,pipelineVersion,job.title||submittedTitle);
    renderJianyingDrafts();
    toast(`“${draft.name}”已加入 ${pipelineVersionDisplay(pipelineVersion)} 剪辑队列`);
  }catch(err){button.disabled=false;button.classList.remove('is-queuing');button.innerHTML='<span>开始剪辑</span>';toast(err.message)}
}

function artifactCard(a){
  const url=`/api/artifacts/${a.id}/content`;let visual=icons.file;
  if((a.mime_type||'').startsWith('image/'))visual=`<img loading="lazy" src="${url}" alt="${escapeHtml(a.title)}">`;
  if((a.mime_type||'').startsWith('video/'))visual=`<video preload="metadata" src="${url}#t=0.1" aria-label="${escapeHtml(a.title)}"></video>`;
  return `<button class="artifact" data-preview="${escapeHtml(a.id)}" data-mime="${escapeHtml(a.mime_type||'')}" data-title="${escapeHtml(a.title)}"><span class="artifact-preview">${visual}</span><span class="artifact-meta"><b>${escapeHtml(a.title)}</b><small>${escapeHtml(a.kind)} · ${bytes(a.size)}</small></span></button>`;
}
function payloadHtml(payload){if(!payload)return '';const value=JSON.stringify(payload,null,2);return `<details class="event-data"><summary>查看执行数据</summary><pre>${escapeHtml(value.length>6000?`${value.slice(0,6000)}\n……`:value)}</pre></details>`;}

function selectedStageId(job){return job.stages.some(s=>s.stage_id===state.selectedStage)?state.selectedStage:(job.current_stage||job.stages[0]?.stage_id);}
function workflowStageStatus(stage){
  if(stage.stage_id==='render'&&stage.result?.total&&['running','succeeded'].includes(stage.status)){
    return `${stage.result.completed}/${stage.result.total} · ${Math.round((stage.progress||0)*100)}%`;
  }
  return labels[stage.status]||stage.status;
}
function workflowHtml(job){const selected=selectedStageId(job);return job.stages.map((s,i)=>`<button type="button" class="stage ${escapeHtml(s.status)} ${s.stage_id===selected?'selected':''}" data-stage-select="${escapeHtml(s.stage_id)}" aria-pressed="${s.stage_id===selected}" ${s.status==='running'?'aria-current="step"':''}><span class="stage-dot">${s.status==='succeeded'?'✓':pluginStageIds.includes(s.stage_id)?'+':String(job.stages.slice(0,i+1).filter(x=>!pluginStageIds.includes(x.stage_id)).length).padStart(2,'0')}</span><span class="stage-copy"><b>${escapeHtml(jobStageLabel(job,s.stage_id,s.name))}</b><small title="${escapeHtml(s.message||workflowStageStatus(s))}">${escapeHtml(workflowStageStatus(s))}</small></span></button>`).join('');}
function workflowKey(job){return `${selectedStageId(job)}:${JSON.stringify(job.stages.map(x=>[x.stage_id,x.status,x.stage_id==='render'?x.progress:null,x.stage_id==='render'?x.result:null]))}`;}
function stageDetailHtml(job){
  const id=selectedStageId(job),stage=job.stages.find(s=>s.stage_id===id)||job.stages[0];
  if(!stage)return `<div class="empty">${icons.empty}<h3>暂无节点</h3><p>任务尚未初始化流程节点。</p></div>`;
  const events=job.events.filter(e=>e.stage_id===id),artifacts=job.artifacts.filter(a=>a.stage_id===id),isCurrent=job.current_stage===id&&jobFlags(job).active,runtime=job.runtime||{};
  const runState=isCurrent?(runtime.process_active?'本地子进程正在执行':runtime.worker_alive?'工作进程正在处理':'后台服务未运行'):(labels[stage.status]||stage.status);
  const isLite=['draft_clean','direct_publish'].includes(job.pipeline_version);
  const rerunnable=job.job_type!=='remix'&&(job.pipeline_version==='draft_clean'?['asr','clean','draft']:job.pipeline_version==='direct_publish'?['asr','story','vision','gate','deliver']:job.pipeline_version==='clean_cut'?['filter','render']:['filter','judge','order','render',...((job.pipeline_version||'v1')==='v1'?pluginStageIds:job.pipeline_version==='pro_cut'?['claim_extract','claim_group']:[]),...(job.pipeline_version==='v2'?['review']:[])]).includes(id),index=job.stages.indexOf(stage),upstreamReady=isLite?(index===0||job.stages[index-1].status==='succeeded'):(index>0&&job.stages[index-1].status==='succeeded');
  const canRerun=rerunnable&&upstreamReady&&!jobFlags(job).active;
  const actionLabel=id==='render'?(stage.status==='succeeded'?'重新渲染成片':'渲染成片'):(stage.status==='succeeded'?'重新执行此节点':'执行此节点');
  return `<div class="stage-detail-head"><div><span class="eyebrow">${pluginStageIds.includes(id)?'PLUGIN':'NODE '+String(job.stages.slice(0,index+1).filter(x=>!pluginStageIds.includes(x.stage_id)).length).padStart(2,'0')}</span><h2>${escapeHtml(jobStageLabel(job,stage.stage_id,stage.name))}</h2><p>${escapeHtml(stage.error||stage.message||(isCurrent?'正在执行，等待本批结果':'等待上游节点完成'))}</p></div><div class="stage-detail-actions"><span class="runtime-state ${isCurrent&&runtime.worker_alive?'live':''}"><i></i>${escapeHtml(runState)}</span>${canRerun?`<button class="button ghost small" data-rerun-stage="${escapeHtml(id)}">${actionLabel}</button>`:''}</div></div>
  <div class="stage-metrics"><div><span>开始时间</span><b>${formatExactTime(stage.started_at)}</b></div><div><span>运行耗时</span><b data-elapsed-from="${escapeHtml(stage.started_at||'')}" data-elapsed-to="${escapeHtml(stage.finished_at||'')}">${stage.started_at?durationText((new Date(stage.finished_at||Date.now())-new Date(stage.started_at))/1000):'—'}</b></div><div><span>最后心跳</span><b data-relative-time="${escapeHtml(job.updated_at||'')}">刚刚</b></div><div><span>节点进度</span><b>${Math.round((stage.progress||0)*100)}%</b></div></div>
  ${isCurrent&&!runtime.worker_alive?'<div class="service-warning"><b>后台服务已停止</b><span>这不是正常等待；重启 LiveCut 后任务会恢复进队。</span></div>':''}
  ${['claim_extract','claim_group'].includes(id) && stage.result ? `<div class="node-section"><div class="node-section-title"><b>${id==='claim_extract'?'候选信息点':'可替代组'}</b></div>${id==='claim_extract'?(stage.result.items||[]).map(item=>`<p><b>ID ${escapeHtml(item.id)} · ${escapeHtml(item.subject)}</b><br>${escapeHtml(item.claims.join('；'))}<br><small>${escapeHtml(item.conditions)} · ${item.standalone?'可独立播放':'依赖上下文'}</small></p>`).join(''):(stage.result.groups||[]).map(group=>`<p><b>${escapeHtml(group.name)}</b> · 候选 ${group.ids.map(escapeHtml).join(' / ')}<br>${escapeHtml(group.reason)}</p>`).join('')||'<p>没有可以确认互相替代的候选组。</p>'}</div>`:''}
  ${id==='order_prune' && stage.result ? `<div class="node-section"><div class="node-section-title"><b>去水审校明细</b><span>${escapeHtml(String(stage.result.before_seconds??0))}s → ${escapeHtml(String(stage.result.after_seconds??0))}s（保底 ${escapeHtml(String(stage.result.min_seconds??80))}s）</span></div>${(stage.result.removed||[]).length?(stage.result.removed||[]).map(item=>`<p><b>删 ID ${escapeHtml(item.id)} · ${escapeHtml(item.category_label||item.category)}（${escapeHtml(String(item.seconds))}s）</b><br>${escapeHtml(item.text)}<br><small>${escapeHtml(item.reason)}</small></p>`).join(''):`<p>${escapeHtml(stage.result.skip_reason||'本次未删除任何片段。')}</p>`}${(stage.result.protected||[]).length?`<p><small>已触发保护跳过 ${(stage.result.protected||[]).length} 段（Hook 或保底时长保护）。</small></p>`:''}</div>`:''}
  <div class="node-section"><div class="node-section-title"><b>该节点执行记录</b><span>${events.length} 条</span></div><div class="node-events">${events.length?events.map(e=>`<article class="node-event ${escapeHtml(e.level)}"><span class="event-mark"></span><div><time>${formatExactTime(e.created_at)}</time><p>${escapeHtml(e.message)}</p>${payloadHtml(e.payload)}</div></article>`).join(''):'<p class="muted-empty">还没有执行记录。</p>'}</div></div>
  <div class="node-section"><div class="node-section-title"><b>该节点产物</b><span>${artifacts.length} 个</span></div>${artifacts.length?`<div class="node-artifacts">${artifacts.map(artifactCard).join('')}</div>`:'<p class="muted-empty">节点完成后，日志、报告或视频会出现在这里。</p>'}</div>`;
}
function stageDetailKey(job){const id=selectedStageId(job),stage=job.stages.find(s=>s.stage_id===id);return JSON.stringify([id,job.status,job.current_stage,job.runtime,stage,job.events.filter(x=>x.stage_id===id).map(x=>x.id),job.artifacts.filter(x=>x.stage_id===id).map(x=>[x.id,x.size])]);}
function artifactsHtml(job){return job.artifacts.length?`<div class="artifacts">${job.artifacts.map(artifactCard).join('')}</div>`:`<div class="empty">${icons.empty}<h3>暂无产物</h3><p>节点完成后会自动登记产物。</p></div>`;}
function artifactsKey(job){return JSON.stringify(job.artifacts.map(x=>[x.id,x.size,x.title]));}
function eventsHtml(job){return job.events.map(e=>`<div class="event ${escapeHtml(e.level)}"><time>${formatTime(e.created_at)} · ${escapeHtml(e.stage_id?stageLabel(e.stage_id):'任务')}</time><p>${escapeHtml(e.message)}</p></div>`).join('')||'<div class="empty">暂无事件</div>';}
function eventsKey(job){return JSON.stringify(job.events.map(x=>x.id));}

const clauseFilters = [
  {key:'s2', label:'S2 放行', countKey:'s2_passed'},
  {key:'s2rej', label:'S2 剔除', countKey:'s2_rejected'},
  {key:'s3', label:'S3 放行', countKey:'usable'},
  {key:'s3rej', label:'S3 剔除', countKey:'rejected_by_s3'},
  {key:'s4', label:'S4 放行', countKey:'s4_selected'},
  {key:'s4rej', label:'S4 剔除', countKey:'s4_rejected'},
  {key:'pending', label:'待 S3 判定', countKey:'s3_pending'},
  {key:'all', label:'全部', countKey:'total'}
];
function reasonText(code){return reasonLabels[code]||code||'';}
function filterClauses(clauses,key){
  if(key==='s2')return clauses.filter(c=>c.s2_usable);
  if(key==='s3')return clauses.filter(c=>c.usable===true);
  if(key==='s2rej')return clauses.filter(c=>!c.s2_usable);
  if(key==='s3rej')return clauses.filter(c=>c.s2_usable&&c.usable===false);
  if(key==='s4')return clauses.filter(c=>c.s4_selected===true).sort((a,b)=>a.order-b.order||a.start-b.start);
  if(key==='s4rej')return clauses.filter(c=>c.s4_selected===false);
  if(key==='pending')return clauses.filter(c=>c.s2_usable&&c.usable==null);
  return clauses;
}
function clauseRow(c,isRemix=false,isCleanCut=false){
  let badge,tone='pending';
  if(!c.s2_usable){tone='no';badge=`<span class="lb-reason">${isRemix?'字面去重':'S2 剔除'} · ${escapeHtml(reasonText(c.s2_reason))}</span>`;}
  else if(isCleanCut){tone='changed';badge=`<span class="lb-changed">${c.rescued?'夹心回捞 · 已保留':'S2 放行 · 直出合片'}</span>`;}
  else if(c.usable==null)badge='<span class="lb-pending">S2 放行 · 等待 S3 判定</span>';
  else if(c.usable===false){tone='no';badge=`<span class="lb-reason">${isRemix?'语义去重':'S3 剔除'} · ${escapeHtml(reasonText(c.reason)||'判为不可用')}</span>`;}
  else if(c.s4_selected===false){tone='no';badge='<span class="lb-reason">S3 放行 · S4 未选入成片</span>';}
  else {tone='changed';badge=`<span class="lb-changed">${isRemix?'保留':c.s4_selected?'S4 放行':'S3 放行'}</span>`;}
  const order=c.order!=null?`<span class="lb-hit">${isCleanCut?`合并区间 #${c.order+1}`:`成片第 ${c.order+1} 段`}</span>`:'';
  const category=isRemix&&c.category?`<span class="lb-hit">${escapeHtml(c.category)}</span>`:'';
  return `<article class="lb-row ${tone}" data-clause-id="${escapeHtml(String(c.id))}"><header><span class="lb-time">${c.start.toFixed(1)}–${c.end.toFixed(1)}s · #${escapeHtml(String(c.id))}</span>${badge}${category}${order}</header><p class="lb-text">${escapeHtml(c.text||'（未识别到口播文字）')}</p></article>`;
}
function paintJobClauses(){
  const box=$('#jobClauses'),data=state.clausesData;if(!box||!data)return;
  const isRemix=data.job_type==='remix',isCleanCut=data.pipeline_version==='clean_cut',isLite=['draft_clean','direct_publish'].includes(data.pipeline_version),counts=data.counts||{};
  const modeKey=isLite?'lite':isCleanCut?'clean_cut':isRemix?'remix':'default';
  const filters=isLite
    ? [{key:'all',label:'已选子句',countKey:'selected'}]
    : isCleanCut
      ? clauseFilters.filter(f=>['s2','s2rej','all'].includes(f.key))
      : isRemix
        ? clauseFilters.filter(f=>!['s4','s4rej'].includes(f.key)).map(f=>({...f,label:({s2:'字面去重后',s3:'最终保留',s2rej:'字面重复',s3rej:'语义重复'})[f.key]||f.label}))
        : clauseFilters;
  if(!filters.some(f=>f.key===state.clausesFilter))state.clausesFilter=isLite?'all':'s2';
  const filter=state.clausesFilter||(isLite?'all':'s2');
  if(!box.querySelector('.clause-list')||box.dataset.clauseMode!==modeKey){
    box.dataset.clauseMode=modeKey;
    box.innerHTML=`<div class="clause-body"><div class="clause-tools" role="group" aria-label="切换放行与剔除列表">${filters.map(f=>`<button type="button" class="tab-button" data-clause-filter="${f.key}">${f.label} <em></em></button>`).join('')}</div><div class="clause-main"><div class="clause-summary" role="status"></div><div class="label-list clause-list"></div></div></div>`;
    $$('[data-clause-filter]',box).forEach(btn=>btn.addEventListener('click',()=>{state.clausesFilter=btn.dataset.clauseFilter;paintJobClauses();$('.clause-list',box).scrollTop=0}));
  }
  filters.forEach(f=>{const btn=$(`[data-clause-filter="${f.key}"]`,box);btn.classList.toggle('active',f.key===filter);btn.setAttribute('aria-pressed',String(f.key===filter));$('em',btn).textContent=counts[f.countKey]??0;});
  $('.clause-summary',box).textContent=isLite
    ? (data.ready?`共 ${counts.total||0} 条 · 精选 ${counts.selected||0} 条${counts.corrections_count?` · 字幕纠错 ${counts.corrections_count} 处`:''}${counts.broll_count?` · 静音垫镜 ${counts.broll_count} 处`:''}`:'等待极简流程完成，生成后自动展示所选文案。')
    : isCleanCut
      ? (data.ready?`共 ${counts.total} 条 · S2 放行 ${counts.s2_passed||0} 条${counts.rescued?`（含夹心回捞 ${counts.rescued} 条）`:''} · 剔除 ${counts.s2_rejected||0} 条 · 跳过 AI 直出合片`:'等待规则粗筛结果，完成后自动显示。')
      : (data.ready?`共 ${counts.total} 条 · S3 已判定 ${(counts.usable||0)+(counts.rejected_by_s3||0)} / ${counts.s2_passed||0} 条 · 待判定 ${counts.s3_pending||0} 条`:'等待规则粗筛结果，判定完成后自动显示。');
  const list=$('.clause-list',box),rows=filterClauses(data.clauses||[],filter);
  const existing=new Map($$('[data-clause-id]',list).map(el=>[el.dataset.clauseId,el]));
  const wanted=new Set(rows.map(c=>String(c.id)));
  existing.forEach((el,id)=>{if(!wanted.has(id))el.remove()});
  $('.muted-empty',list)?.remove();
  let cursor=list.firstElementChild;
  rows.forEach(c=>{
    const html=clauseRow(c,isRemix,isCleanCut),id=String(c.id);let el=existing.get(id);
    if(!el){const template=document.createElement('template');template.innerHTML=html;el=template.content.firstElementChild;el.dataset.rowKey=html;}
    else if(el.dataset.rowKey!==html){const template=document.createElement('template');template.innerHTML=html;const updated=template.content.firstElementChild;el.className=updated.className;el.innerHTML=updated.innerHTML;el.dataset.rowKey=html;}
    if(el!==cursor)list.insertBefore(el,cursor);cursor=el.nextElementSibling;
  });
  if(!rows.length)list.innerHTML=`<p class="muted-empty">${data.ready?'该分类下暂无结果。真实判定返回后自动更新。':'流程到达 S2 后，这里将显示子句。'}</p>`;
}
async function loadJobClauses(jobId){
  if(!$('#jobClauses'))return;
  try{
    const data=await api(`/api/jobs/${jobId}/clauses`);
    if(location.hash!==`#/jobs/${jobId}`)return;
    if(state.clausesJob!==jobId)state.clausesFilter='s2';
    state.clausesJob=jobId;state.clausesData=data;paintJobClauses();
  }catch(err){if(location.hash===`#/jobs/${jobId}`){const summary=$('.clause-summary');if(summary)summary.textContent=`结果连接中断 · ${err.message}`;else $('#jobClauses').textContent=err.message;}}
}

function jobLiteSummaryHtml(job){
  if(!['draft_clean','direct_publish'].includes(job?.pipeline_version))return '';
  const d=job.deliverables||{};
  const qc=d.qc_gate||null;
  const draftName=d.jianying_draft_name||'';
  const draftDir=d.jianying_draft_dir||'';
  const mp4Id=d.mp4_artifact_id||'';
  const brollCount=Number(d.broll_count||0);
  if(!qc&&!draftDir&&!draftName&&!mp4Id)return '';
  let qcHtml='';
  if(qc){
    const isGreen=qc.status==='green'||qc.passed===true;
    const blockers=Array.isArray(qc.blockers)?qc.blockers:[];
    const warnings=Array.isArray(qc.warnings)?qc.warnings:[];
    const reasonsHtml=(blockers.length||warnings.length)?`<div class="qc-gate-reasons">${blockers.map(r=>`<span class="qc-reason-blocker">拦截：${escapeHtml(r)}</span>`).join('')}${warnings.map(r=>`<span class="qc-reason-warn">提示：${escapeHtml(r)}</span>`).join('')}</div>`:'';
    qcHtml=`<div class="qc-gate-bar ${isGreen?'green':'yellow'}" data-qc-status="${isGreen?'green':'yellow'}">
      <div><div class="qc-gate-status"><span class="qc-gate-dot"></span><span>${isGreen?'绿灯可直发':'黄灯已拦截落草稿'}</span></div>${reasonsHtml}</div>
      <div class="qc-gate-metrics"><span>质检评分 <b>${escapeHtml(String(qc.score??'—'))} 分</b></span><span>静音垫镜 <b>${brollCount} 处</b></span></div>
    </div>`;
  }
  const hasDraft=Boolean(draftDir||draftName);
  const deliverHtml=(hasDraft||mp4Id)?`<div class="lite-deliver-row">
    <div class="lite-draft-meta">
      <b>${hasDraft?`剪映草稿 · ${escapeHtml(draftName||'已生成')}`:'交付产物'}</b>
      ${draftDir?`<code title="${escapeHtml(draftDir)}">${escapeHtml(draftDir)}</code>`:''}
    </div>
    <div class="lite-deliver-actions">
      ${draftDir?`<button type="button" class="button ghost small" id="openDraftFolder" data-open-draft-folder="${escapeHtml(job.id)}">${icons.folder}打开草稿目录</button>`:''}
      ${mp4Id?`<a class="button primary small" id="downloadDirectMp4" href="/api/artifacts/${escapeHtml(mp4Id)}/content" download>下载直发 MP4</a>`:''}
    </div>
  </div>`:'';
  return `<div class="panel lite-summary-panel">${qcHtml}${deliverHtml}</div>`;
}
function jobLiteSummaryKey(job){
  const d=job?.deliverables||{};
  return JSON.stringify([job?.pipeline_version,d.qc_gate,d.jianying_draft_name,d.jianying_draft_dir,d.mp4_artifact_id,d.broll_count]);
}
function bindLiteSummary(jobId){
  const btn=$('#openDraftFolder');
  if(btn&&!btn.dataset.bound){
    btn.dataset.bound='true';
    btn.addEventListener('click',async()=>{
      try{await api(`/api/jobs/${jobId}/open-folder`,{method:'POST',body:JSON.stringify({target:'draft'})});toast('已打开剪映草稿目录')}
      catch(err){toast(err.message)}
    });
  }
}

function jobControlsHtml(job){
  const folder=job.deliverables||{};
  return `${statusCell(job)}
    ${job.status==='completed'&&folder.exists?`${folder.folder?`<span class="folder-path" title="${escapeHtml(folder.folder)}">${escapeHtml(folder.folder)}</span>`:''}<button class="button ghost small" id="openDeliverableFolder">${icons.folder}打开成片文件夹</button>`:''}
    ${job.status==='failed'?`<button class="button ghost small" id="retryJob">重新开始</button>`:''}
    <button class="button ghost small" id="restartJob">重置任务</button>
    ${jobFlags(job).active?'<button class="button danger small" id="cancelJob">取消任务</button>':''}
    <button class="button danger small" id="deleteJob">删除任务</button>`;
}
function deliverablesControlsKey(job){return JSON.stringify([job.status,job.deliverables&&job.deliverables.exists,job.deliverables&&job.deliverables.folder]);}

function patchJobRegion(selector,html,key){const region=$(selector);if(!region||region.dataset.renderKey===key)return false;region.innerHTML=html;region.dataset.renderKey=key;return true;}
function markJobDisconnected(){const indicator=$('#jobConnectionState');if(indicator){indicator.classList.add('offline');indicator.textContent='连接已中断 · 正在重试'}const runtime=$('.runtime-state.live');if(runtime){runtime.classList.remove('live');runtime.innerHTML='<i></i>无法连接后台服务';}}
function scheduleJobPoll(jobId,job){clearTimeout(state.poll);if(jobFlags(job).active)state.poll=setTimeout(()=>{if(location.hash===`#/jobs/${jobId}`)refreshJob(jobId).catch(()=>{markJobDisconnected();scheduleJobPoll(jobId,state.job||job)})},1800);}
function bindArtifactPreviews(root=document){$$('[data-preview]',root).forEach(x=>{if(x.dataset.previewBound)return;x.dataset.previewBound='true';x.addEventListener('click',()=>previewArtifact(x.dataset.preview,x.dataset.mime,x.dataset.title))});}

function bindJobControls(jobId){
  const open=$('#openDeliverableFolder');
  if(open)open.addEventListener('click',async()=>{try{await api(`/api/jobs/${jobId}/open-folder`,{method:'POST',body:'{}'});toast('已打开成片文件夹')}catch(err){toast(err.message)}});
  const cancel=$('#cancelJob');
  if(cancel)cancel.addEventListener('click',async()=>{try{await api(`/api/jobs/${jobId}/cancel`,{method:'POST',body:'{}'});toast('任务已取消');await refreshJob(jobId)}catch(err){toast(err.message)}});
  const retry=$('#retryJob');
  if(retry)retry.addEventListener('click',async()=>{try{await api(`/api/jobs/${jobId}/retry`,{method:'POST',body:'{}'});toast('任务已重新开始');await refreshJob(jobId)}catch(err){toast(err.message)}});
  const restart=$('#restartJob');
  if(restart)restart.addEventListener('click',async()=>{
    if(!confirm('确定要重置该任务吗？所有阶段执行进度和产物将被清除，并从头重新开始。'))return;
    try{await api(`/api/jobs/${jobId}/restart`,{method:'POST',body:'{}'});toast('任务已重置');await refreshJob(jobId)}catch(err){toast(err.message)}
  });
  const del=$('#deleteJob');
  if(del)del.addEventListener('click',async()=>{
    if(!confirm('确定要彻底删除该任务吗？此操作将删除全部执行数据与产物，且不可恢复。'))return;
    try{await api(`/api/jobs/${jobId}/delete`,{method:'POST',body:'{}'});toast('任务已删除');location.hash='#/queue'}catch(err){toast(err.message)}
  });
  $$('[data-mark-delivered]').forEach(x=>x.addEventListener('click',async()=>{
    try{await api(`/api/jobs/${x.dataset.markDelivered}/delivered`,{method:'POST',body:'{}'});toast('已标记为已剪辑');await refreshJob(jobId)}catch(err){toast(err.message)}
  }));
}
function bindStageSelection(jobId){
  $$('[data-stage-select]').forEach(button=>{
    if(button.dataset.stageBound)return;button.dataset.stageBound='true';
    button.addEventListener('click',()=>{
      state.selectedStage=button.dataset.stageSelect;
      patchJobRegion('#jobWorkflow',workflowHtml(state.job),workflowKey(state.job));
      patchJobRegion('#jobStageDetail',stageDetailHtml(state.job),stageDetailKey(state.job));
      bindStageSelection(jobId);bindStageRerun(jobId);bindArtifactPreviews($('#jobStageDetail'));updateLiveTimes();
    });
  });
}
function bindStageRerun(jobId){
  $$('[data-rerun-stage]').forEach(button=>{
    if(button.dataset.rerunBound)return;button.dataset.rerunBound='true';
    button.addEventListener('click',async()=>{
      const stageId=button.dataset.rerunStage,isCleanCut=state.job?.pipeline_version==='clean_cut',isLite=['draft_clean','direct_publish'].includes(state.job?.pipeline_version),label=jobStageLabel(state.job,stageId)||stageLabel(stageId);
      const impact=isLite
        ? '将从当前节点重新运行精简链路并更新剪映草稿与质检交付结果。'
        : isCleanCut
        ? (stageId==='render'?'将复用现有 S2 规则粗筛结果，重新合并区间并渲染合片、SRT 字幕与 TXT 文案。':'将复用已有 S1 数据并按最新词表重跑 S2 规则粗筛，然后自动继续合片渲染与字幕生成。')
        : (stageId==='order_prune'?'将基于原 S4 选片重新去水审校，并自动继续渲染。':['claim_extract','claim_group'].includes(stageId)?'将重跑此插件节点，并自动继续后续节点、S4 编排与渲染。':stageId==='render'?'将复用现有 S3、S4 结果，仅重新渲染成片。':stageId==='filter'?'将重跑 S2，并自动继续 S3、S4、渲染。':stageId==='judge'?'将重跑 S3，并自动继续 S4、渲染。':'将重跑 S4，并自动继续渲染。');
      if(!confirm(`确定从“${label}”开始重跑吗？${impact}会一直执行到出片；历史成片文件不会删除。`))return;
      button.disabled=true;
      try{
        await api(`/api/jobs/${jobId}/rerun-stage`,{method:'POST',body:JSON.stringify({stage_id:stageId})});
        state.clausesJob=null;state.clausesData=null;toast(`${label}已加入队列`);await refreshJob(jobId);
      }catch(err){button.disabled=false;toast(err.message)}
    });
  });
}
function updateLiveTimes(){
  $$('[data-elapsed-from]').forEach(el=>{if(!el.dataset.elapsedFrom)return;const end=el.dataset.elapsedTo?new Date(el.dataset.elapsedTo):new Date();el.textContent=durationText((end-new Date(el.dataset.elapsedFrom))/1000)});
  $$('[data-relative-time]').forEach(el=>{if(!el.dataset.relativeTime)return;const seconds=Math.max(0,Math.floor((Date.now()-new Date(el.dataset.relativeTime))/1000));el.textContent=seconds<5?'刚刚':`${durationText(seconds)}前`});
}

async function refreshJob(jobId){
  clearTimeout(state.poll);if(location.hash!==`#/jobs/${jobId}`)return;
  const job=await api(`/api/jobs/${jobId}`);if(location.hash!==`#/jobs/${jobId}`)return;state.job=job;
  const connection=$('#jobConnectionState');if(connection){connection.classList.remove('offline');connection.innerHTML='<i></i>实时连接正常';}
  if(patchJobRegion('#jobControls',jobControlsHtml(job),deliverablesControlsKey(job)))bindJobControls(jobId);
  if(patchJobRegion('#jobLiteSummary',jobLiteSummaryHtml(job),jobLiteSummaryKey(job)))bindLiteSummary(jobId);
  const aiConfig=$('#jobAiConfiguration');if(aiConfig)aiConfig.textContent=jobAiConfigurationText(job);
  const meta=$('#jobProgressMeta');if(meta)meta.textContent=`${Math.round(job.progress||0)}% · 当前节点 ${jobStageLabel(job,job.current_stage)||'—'}`;
  if(patchJobRegion('#jobWorkflow',workflowHtml(job),workflowKey(job)))bindStageSelection(jobId);
  if(patchJobRegion('#jobStageDetail',stageDetailHtml(job),stageDetailKey(job))){bindStageRerun(jobId);bindArtifactPreviews($('#jobStageDetail'));updateLiveTimes();}
  const heartbeat=$('[data-relative-time]');if(heartbeat)heartbeat.dataset.relativeTime=job.updated_at||'';
  if(patchJobRegion('#jobArtifacts',artifactsHtml(job),artifactsKey(job)))bindArtifactPreviews($('#jobArtifacts'));
  patchJobRegion('#jobEvents',eventsHtml(job),eventsKey(job));
  await loadJobClauses(jobId);
  scheduleJobPoll(jobId,job);
}
async function renderJob(jobId){
  setCrumb('任务详情');loading();const job=await api(`/api/jobs/${jobId}`);
  state.job=job;state.selectedStage=job.current_stage||job.stages[0]?.stage_id;
  const controls=$('#jobControls');controls.innerHTML=jobControlsHtml(job);controls.dataset.renderKey=deliverablesControlsKey(job);
  app.innerHTML=`<div class="task-detail-page"><div class="task-heading"><a href="#/queue" class="back-link" aria-label="返回队列">${icons.arrow}</a><div class="detail-title"><h1 title="${escapeHtml(job.title)}">${escapeHtml(job.title)}${jobTypeTag(job)}</h1><div class="task-meta"><span title="${escapeHtml(job.source_path)}">${escapeHtml(job.source_path)}${jobTargetText(job,'目标')}</span><time title="任务创建时间">${formatTime(job.created_at||job.updated_at)}</time><span id="jobAiConfiguration">${escapeHtml(jobAiConfigurationText(job))}</span></div></div></div>
  <div id="jobLiteSummary" data-render-key="${escapeHtml(jobLiteSummaryKey(job))}">${jobLiteSummaryHtml(job)}</div>
  <div class="panel task-workflow"><div class="panel-head"><div><h2>剪辑流程</h2><p id="jobProgressMeta">${Math.round(job.progress||0)}% · 当前节点 ${escapeHtml(jobStageLabel(job,job.current_stage)||'—')}</p></div><span class="connection-state" id="jobConnectionState"><i></i>实时连接正常</span></div><div class="workflow" id="jobWorkflow" data-render-key="${escapeHtml(workflowKey(job))}">${workflowHtml(job)}</div></div>
  <div class="task-workspace"><section class="panel task-results"><div id="jobClauses"></div></section>
  <aside class="task-inspector"><div class="panel stage-detail" id="jobStageDetail" data-render-key="${escapeHtml(stageDetailKey(job))}">${stageDetailHtml(job)}</div>
  <details class="panel task-extra"><summary>任务产物 <span>${job.artifacts.length} 个</span></summary><div id="jobArtifacts" data-render-key="${escapeHtml(artifactsKey(job))}">${artifactsHtml(job)}</div></details>
  <details class="panel task-extra"><summary>全部执行事件</summary><div class="timeline" id="jobEvents" data-render-key="${escapeHtml(eventsKey(job))}">${eventsHtml(job)}</div></details></aside></div></div>`;
  bindJobControls(jobId);bindLiteSummary(jobId);bindStageSelection(jobId);bindStageRerun(jobId);bindArtifactPreviews(app);updateLiveTimes();scheduleJobPoll(jobId,job);loadJobClauses(jobId);
}

async function previewArtifact(id,mime,title){
  const dialog=$('#previewDialog'),body=$('#previewBody'),url=`/api/artifacts/${id}/content`;body.innerHTML='<div class="loading"><div class="spinner"></div>加载产物</div>';dialog.showModal();
  if(mime.startsWith('image/'))body.innerHTML=`<img src="${url}" alt="${escapeHtml(title)}">`;
  else if(mime.startsWith('video/'))body.innerHTML=`<video src="${url}" controls autoplay></video>`;
  else {const text=await fetch(url).then(r=>r.text());body.innerHTML=`<pre>${escapeHtml(text)}</pre>`;}
}

async function renderSkill(){
  setCrumb('Skill 管理');loading();const data=await api('/api/skill');
  app.innerHTML=`<div class="hero"><div><span class="eyebrow">AGENT CONTRACT</span><h1>Skill 管理</h1><p>这份薄 Skill 只负责教第三方 Agent 如何调用 MCP，生产状态与规则由本地系统维护。</p></div><button class="button primary" id="saveSkill">保存版本</button></div>
  <div class="editor-layout"><div class="panel"><div class="panel-head"><div><h2>SKILL.md</h2><p>${escapeHtml(data.path)}</p></div><span class="status ${data.exists?'completed':'failed'}">${data.exists?'有效':'不存在'}</span></div><textarea class="code-editor" id="skillEditor" spellcheck="false">${escapeHtml(data.content)}</textarea></div>
  <div class="panel"><div class="panel-head"><div><h2>设计原则</h2><p>让 Skill 保持轻量</p></div></div><div class="info-list"><div class="info-item"><span>文件大小</span><b>${bytes(data.bytes)}</b></div><div class="info-item"><span>职责</span><b>触发、轮询、提交决策</b></div><div class="info-item"><span>不应包含</span><b>渲染实现、缓存、状态机、完整日志</b></div><div class="info-item"><span>版本保护</span><b>每次保存自动备份旧版</b></div></div></div></div>`;
  $('#saveSkill').addEventListener('click',async()=>{try{await api('/api/skill',{method:'PUT',body:JSON.stringify({content:$('#skillEditor').value})});toast('Skill 已保存并备份')}catch(e){toast(e.message)}});
}

async function renderMcp(){
  setCrumb('MCP 接入');loading();const data=await api('/api/mcp');state.mcp=data;const first=Object.keys(data.configs)[0];
  app.innerHTML=`<div class="hero"><div><span class="eyebrow">MODEL-AGNOSTIC BRIDGE</span><h1>MCP 接入</h1><p>WorkBuddy、Codex、Antigravity、OpenCode 等客户端共享同一套剪辑能力与任务状态。</p></div>${status(data.enabled?'completed':'failed')}</div><div class="detail-grid"><div><div class="panel"><div class="panel-head"><div><h2>客户端配置</h2><p>${escapeHtml(data.url)}</p></div><button class="button ghost small" id="rotateToken">轮换密钥</button></div><div class="connection-tabs">${Object.keys(data.configs).map((k,i)=>`<button class="tab-button ${i===0?'active':''}" data-config="${escapeHtml(k)}">${escapeHtml(k)}</button>`).join('')}</div><div class="config-box"><pre id="configText">${escapeHtml(JSON.stringify(data.configs[first],null,2))}</pre><button class="button ghost small copy-button" id="copyConfig">复制</button></div></div><div class="panel"><div class="panel-head"><div><h2>公开工具</h2><p>${data.tools.length} 个业务级动作</p></div></div><div class="tools-list">${data.tools.map(t=>`<div class="tool-card"><code>${escapeHtml(t.name)}</code><p>${escapeHtml(t.description)}</p></div>`).join('')}</div></div></div><div class="panel"><div class="panel-head"><div><h2>连接状态</h2><p>本地 Streamable HTTP</p></div></div><div class="info-list"><div class="info-item"><span>Endpoint</span><code>${escapeHtml(data.url)}</code></div><div class="info-item"><span>认证</span><b>Bearer Token</b></div><div class="info-item"><span>当前密钥</span><code>${escapeHtml(data.token)}</code></div><div class="info-item"><span>安全边界</span><b>默认只监听 127.0.0.1</b></div></div></div></div>`;
  $$('[data-config]').forEach(btn=>btn.addEventListener('click',()=>{$$('[data-config]').forEach(x=>x.classList.remove('active'));btn.classList.add('active');$('#configText').textContent=JSON.stringify(data.configs[btn.dataset.config],null,2)}));
  $('#copyConfig').addEventListener('click',()=>navigator.clipboard.writeText($('#configText').textContent).then(()=>toast('配置已复制')));
  $('#rotateToken').addEventListener('click',async()=>{if(!confirm('旧密钥会立即失效，继续吗？'))return;await api('/api/mcp/token',{method:'POST',body:'{}'});toast('密钥已轮换');renderSettingsPage('mcp')});
}

async function renderSettings(tab='ai'){
  setCrumb('系统设置');loading();const data=await api(tab==='ai'?'/api/settings':'/api/settings?include_models=0');
  const opts=(map,selected)=>Object.entries(map).map(([value,label])=>`<option value="${value}" ${value===selected?'selected':''}>${label}</option>`).join('');
  const modelOpts=(provider,selected)=>{
    let models=data.ai_models?.[provider]||data.ai_models?.auto||[{id:'auto',name:'自动选择'}];
    if(selected&&selected!=='auto'&&!models.some(model=>model.id===selected))models=[{id:selected,name:'已保存的模型（目录暂未显示）'},...models];
    const selectedExists=models.some(model=>model.id===selected);
    return models.map(model=>`<option value="${escapeHtml(model.id)}" ${model.id===(selectedExists?selected:'auto')?'selected':''}>${escapeHtml(model.name)}${model.id==='auto'?'':`（${escapeHtml(model.id)}）`}</option>`).join('');
  };
  const selectedProvider=data.ai_provider||'auto';
  const providerNames={api:'API Key 直连',opencode:'OpenCode',codex:'Codex',workbuddy:'WorkBuddy',antigravity:'Antigravity'};
  const fallbacks=(data.ai_fallbacks||[]).map(item=>({...item}));
  const settingIcons={
    '◇':'<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9z"/><path d="m4 7.5 8 4.5 8-4.5M12 12v9"/>',
    '⌘':'<rect x="4" y="3" width="16" height="18" rx="3"/><circle cx="12" cy="9" r="2.5"/><path d="M7.5 17c.5-4 8.5-4 9 0"/>',
    '↗':'<path d="m10 13 4-4M9 16l-2 2a4 4 0 0 1-6-6l4-4a4 4 0 0 1 6 0M15 8l2-2a4 4 0 0 1 6 6l-4 4a4 4 0 0 1-6 0" transform="translate(1 0) scale(.9)"/>',
    '☁':'<path d="M6 18h12a4 4 0 0 0 1-8 7 7 0 0 0-13-1 4.5 4.5 0 0 0 0 9z"/>'
  };
  const cardHead=(icon,title,description,tag='header')=>`<${tag} class="settings-card-head"><span class="settings-card-icon" aria-hidden="true"><svg viewBox="0 0 24 24">${settingIcons[icon]}</svg></span><div><h2>${title}</h2><p>${description}</p></div></${tag}>`;
  const saveBar=`<footer class="settings-save-bar"><span>保存后用于新执行或手动重试的任务</span><button class="button primary" type="submit" form="settingsForm">保存设置</button></footer>`;
  const ai=tab==='ai';
  app.innerHTML=`<div class="settings-page">
  <div class="hero settings-hero"><div><span class="eyebrow">WORKSPACE SETTINGS</span><h1>系统设置</h1><p>管理 AI 连接、运行环境与工作空间偏好。</p></div><span class="settings-local-note">配置保存在本机</span></div>
  <div id="settingsNavSlot"></div>
  ${ai?`<div class="settings-page-heading"><div><h2>AI 配置</h2><p>选择执行模型，并管理它使用的账号或服务凭据。</p></div><span class="settings-label">模型与连接</span></div>
  <form id="settingsForm" class="settings-workspace">
    <section class="settings-card settings-strategy">
      ${cardHead('◇','执行模型','决定剪辑任务使用的引擎、提供方和模型。')}
      <div class="settings-form settings-model-grid">
        <label>AI 引擎<select name="ai_engine">${opts({llm:'AI 模型（账号或 API Key）',jev:'JEV（Typesafe 云）'},data.ai_engine||'llm')}</select><small>使用 AI 模型或独立的 JEV 云端服务。</small></label>
        <label>AI 提供方<select name="ai_provider" id="aiProvider">${opts({auto:'自动选择',api:'API Key 直连',opencode:'OpenCode',codex:'Codex',workbuddy:'WorkBuddy',antigravity:'Antigravity'},selectedProvider)}</select><small>自动选择会根据本机可用连接决定。</small></label>
        <label>AI 模型<select name="ai_model" id="aiModel">${modelOpts(selectedProvider,data.ai_model||'auto')}</select><small>模型列表随提供方切换。</small></label>
      </div>
      <div class="settings-model-tools"><div class="job-row-actions" id="modelTestRow"><button class="button ghost" id="testModel" type="button">测试模型</button><small id="modelTestStatus" role="status"></small></div>
      <div class="job-row-actions" id="modelRefreshRow"><button class="button ghost" id="refreshModels" type="button">刷新模型列表</button><small id="modelCatalogStatus" role="status"></small></div></div>
      <section class="settings-fallbacks" aria-labelledby="fallbackHeading">
        <div class="settings-fallback-heading"><div><h3 id="fallbackHeading">备用模型列表</h3><p>S3 / S4 模型报错、额度不足或超时后，按列表顺序尝试。全部失败才停止任务。</p></div><span id="fallbackCount" class="settings-label"></span></div>
        <ol id="fallbackList" class="settings-fallback-list"></ol>
        <div class="settings-fallback-picker">
          <label>提供方<select id="fallbackProvider">${opts(providerNames,'codex')}</select></label>
          <label>模型<select id="fallbackModel" aria-label="备用模型"></select></label>
          <button type="button" class="button ghost" id="addFallback">添加备用</button>
        </div>
        <small class="settings-fallback-note">可混用不同提供方；请先完成对应客户端登录。API 模型共用下方配置的服务地址和密钥。添加后点击「保存设置」生效。</small>
        <p id="fallbackError" class="form-error" role="status"></p>
      </section>
    </section>
    <details class="settings-card settings-jev" ${data.ai_engine==='jev'?'open':''}>
      ${cardHead('☁','JEV 云端','使用 JEV 引擎时展开配置服务地址与密钥。','summary')}
      <div class="settings-form settings-two-fields"><label>JEV Base URL<input name="jev_base_url" value="${escapeHtml(data.jev_base_url||'')}" placeholder="填写 JEV 服务地址"></label>
      <label>JEV API Key<input type="password" name="jev_api_key" value="${escapeHtml(data.jev_api_key||'')}" placeholder="留空保持现有密钥" autocomplete="new-password"><small>${data.jev_api_key_configured?'已配置密钥；留空或保留掩码即可继续使用。':'尚未配置密钥。'}</small></label></div>
    </details>
    <p class="form-error" id="settingsError" role="alert"></p>
    ${saveBar}
  </form>
  <div class="settings-section-heading"><h3>连接与凭据</h3><p>按所选提供方配置对应连接，各模块独立保存。</p></div>
  <div class="settings-connections">
    <section class="settings-card settings-codex">
      ${cardHead('⌘','Codex 账号','通过账号登录，授权本机使用 Codex。')}
      <div class="settings-card-body"><div class="settings-connection-state"><span class="settings-state-dot"></span><span id="codexConnection" role="status">正在检查登录状态…</span></div>
      <div class="job-row-actions"><button class="button primary" id="codexLogin" type="button">登录 Codex</button><button class="button" id="codexCancel" type="button">取消登录</button><button class="button ghost" id="codexLogout" type="button">退出登录</button></div>
      <p id="codexLoginMessage" role="status"></p><a id="codexLoginLink" target="_blank" rel="noopener" hidden>打开官方登录页面 ↗</a>
      <div class="settings-card-note">使用 WorkBuddy、OpenCode 或 Antigravity 时，请先在对应客户端完成登录。</div></div>
    </section>
    <section class="settings-card settings-api">
      ${cardHead('↗','API Key 接入','连接兼容 OpenAI API 的模型服务。')}
      <form id="aiConnectionForm" class="settings-form">
        <div class="settings-connection-state"><span class="settings-state-dot"></span><span id="apiKeyState" role="status">正在检查配置…</span></div>
        <label>服务地址<input name="base_url" value="https://api.openai.com/v1" placeholder="https://服务地址/v1"></label>
        <label>模型名称<input name="model" placeholder="填写服务商提供的具体模型名称" required></label>
        <label>API Key<input name="api_key" type="password" autocomplete="new-password" placeholder="留空保留已有密钥"><small>密钥保存在本机系统安全存储中，不显示原文。</small></label>
        <div class="job-row-actions"><button class="button primary" type="submit">保存并使用 API</button><button class="button" id="testAI" type="button">测试连接</button><button class="button ghost" id="clearAIKey" type="button">删除密钥</button></div>
      </form>
    </section>
  </div><p class="form-error" id="aiConnectionError" role="status"></p>`:`
  <div class="settings-page-heading"><div><h2>运行环境</h2><p>管理本地切片内核与外部 Agent 接入。</p></div></div>
  <form id="settingsForm" class="settings-workspace">
    <section class="settings-card">${cardHead('◇','本地运行环境','内置切片内核随应用版本一起升级。')}
    <div class="settings-form settings-two-fields"><label>内置切片内核<input value="${escapeHtml(data.engine_path||'')}" readonly><small>${data.engine_bundled?'使用项目自带内核。':'当前使用外部引擎路径。'}</small></label>
    <label>引擎 Python<input name="engine_python" value="${escapeHtml(data.engine_python||'')}"><small>建议使用项目独立的 Python 3.13 环境。</small></label></div></section>
    <section class="settings-card">${cardHead('↗','云端服务器','保存后自动连接云端管理，无需账号密码。')}<div class="settings-form"><label>服务器地址<input name="cloud_server" type="url" value="${escapeHtml(data.cloud_server||'')}" placeholder="http://192.168.1.240:8088"><small>地址保存在本机，重启后继续使用。</small></label></div></section>
    <section class="settings-card">${cardHead('↗','Agent 接入','配置 Skill 文件与 MCP 服务。')}<div class="settings-form"><label>Skill 路径<input name="skill_path" value="${escapeHtml(data.skill_path||'')}"></label>
    <label class="settings-checkbox"><input type="checkbox" name="mcp_enabled" ${data.mcp_enabled?'checked':''}><span>启用 MCP 服务<small>允许外部 Agent 提交剪辑任务。</small></span></label></div></section>
    <p class="form-error" id="settingsError" role="alert"></p>${saveBar}
  </form>`}</div>`;
  $('#settingsForm').addEventListener('submit',async e=>{
    e.preventDefault();const f=new FormData(e.target),error=$('#settingsError');error.textContent='';
    const payload=Object.fromEntries(f);
    if(ai)payload.ai_fallbacks=fallbacks;
    if(!ai)payload.mcp_enabled=f.get('mcp_enabled')==='on';
    const button=e.submitter;button.disabled=true;
    try{await api('/api/settings',{method:'PUT',body:JSON.stringify(payload)});toast('设置已保存')}
    catch(err){error.textContent=err.message}
    finally{button.disabled=false}
  });
  if(!ai)return;
  const paintFallbacks=()=>{
    $('#fallbackCount').textContent=`${fallbacks.length} / 20`;
    $('#fallbackList').innerHTML=fallbacks.length?fallbacks.map((item,index)=>`<li><span class="settings-fallback-index">${index+1}</span><div class="settings-fallback-model"><b>${escapeHtml(item.model)}</b><small>${escapeHtml(providerNames[item.provider]||item.provider)}</small></div><div class="settings-fallback-actions"><button class="button ghost small" type="button" data-fallback-up="${index}" aria-label="上移备用模型 ${index+1}" ${index===0?'disabled':''}>↑</button><button class="button ghost small" type="button" data-fallback-down="${index}" aria-label="下移备用模型 ${index+1}" ${index===fallbacks.length-1?'disabled':''}>↓</button><button class="button ghost small" type="button" data-fallback-remove="${index}" aria-label="删除备用模型 ${index+1}">删除</button></div></li>`).join(''):'<li class="settings-fallback-empty">尚未添加备用模型 · 当前仅使用上方主模型</li>';
    $('#addFallback').disabled=fallbacks.length>=20;
  };
  const updateFallbackModels=(reset=true)=>{
    const provider=$('#fallbackProvider').value;
    const selected=reset?'auto':$('#fallbackModel').value;
    $('#fallbackModel').innerHTML=modelOpts(provider,selected);
  };
  $('#fallbackProvider').addEventListener('change',()=>updateFallbackModels());
  $('#addFallback').addEventListener('click',()=>{
    const item={provider:$('#fallbackProvider').value,model:$('#fallbackModel').value.trim()};
    const error=$('#fallbackError');error.textContent='';
    if(!item.model||(item.provider==='api'&&item.model==='auto')){error.textContent='请选择具体模型；API 模型请先在下方配置';return;}
    if(fallbacks.some(saved=>saved.provider===item.provider&&saved.model===item.model)){error.textContent='该备用模型已在列表中';return;}
    if(fallbacks.length>=20)return;
    fallbacks.push(item);paintFallbacks();
  });
  $('#fallbackList').addEventListener('click',e=>{
    const button=e.target.closest('button');if(!button)return;
    let index,target;
    if(button.dataset.fallbackRemove!==undefined){fallbacks.splice(Number(button.dataset.fallbackRemove),1);}
    else{
      const up=button.dataset.fallbackUp!==undefined;
      index=Number(up?button.dataset.fallbackUp:button.dataset.fallbackDown);target=index+(up?-1:1);
      if(target<0||target>=fallbacks.length)return;
      [fallbacks[index],fallbacks[target]]=[fallbacks[target],fallbacks[index]];
    }
    paintFallbacks();
    $('#fallbackError').textContent='';
  });
  paintFallbacks();updateFallbackModels();
  setupAIConnection(modelOpts);
  $('[name="ai_engine"]').addEventListener('change',e=>{$('.settings-jev').open=e.target.value==='jev'});
  const refreshableProviders=new Set(['workbuddy','antigravity']);
  const showCatalogStatus=()=>{
    const provider=$('#aiProvider').value;
    $('#modelRefreshRow').hidden=!refreshableProviders.has(provider);
    if(!refreshableProviders.has(provider))return;
    const info=data.ai_model_catalogs?.[provider]||{};
    const descriptions=provider==='antigravity'
      ?{cli:'已读取本机 Antigravity CLI 模型目录',builtin:info.cli_found?'当前为内置参考目录，CLI 暂未返回结果，请检查登录后刷新':'当前为内置参考目录，未检测到本机 Antigravity CLI'}
      :{cli_desktop:'已同步 WorkBuddy 客户端目录，并由 CLI 确认',cli:'已读取当前 CLI 模型目录',desktop:'已读取客户端目录，CLI 尚未确认',product:'当前为安装包参考目录',builtin:'当前为内置参考目录，请打开并登录 WorkBuddy 后刷新'};
    const fallbackText=provider==='antigravity'?'可刷新 Antigravity 模型目录':'可刷新 WorkBuddy 模型目录';
    $('#modelCatalogStatus').textContent=(descriptions[info.source]||fallbackText)+(info.count?` · ${info.count} 个选项`:'');
  };
  showCatalogStatus();
  $('#aiProvider').addEventListener('change',e=>{$('#aiModel').innerHTML=modelOpts(e.target.value,'auto');$('#modelTestStatus').textContent='';showCatalogStatus()});
  $('#aiModel').addEventListener('change',()=>{$('#modelTestStatus').textContent=''});
  $('#testModel').addEventListener('click',async()=>{
    const button=$('#testModel'),status=$('#modelTestStatus');
    button.disabled=true;status.textContent='正在测试调用，请稍候…';
    try{
      const result=await api('/api/ai/test-model',{method:'POST',body:JSON.stringify({provider:$('#aiProvider').value,model:$('#aiModel').value})});
      status.textContent=result.message||'测试通过';
    }catch(err){status.textContent=err.message}
    finally{button.disabled=false}
  });
  $('#refreshModels').addEventListener('click',async()=>{
    const button=$('#refreshModels'),provider=$('#aiProvider').value;
    button.disabled=true;button.textContent='刷新中…';
    try{
      const fresh=await api(`/api/settings?refresh_models=1&provider=${encodeURIComponent(provider)}`);
      data.ai_models=fresh.ai_models;data.ai_model_catalogs=fresh.ai_model_catalogs;
      const selected=$('#aiModel').value;
      $('#aiModel').innerHTML=modelOpts($('#aiProvider').value,selected);
      showCatalogStatus();updateFallbackModels(false);toast('模型列表已刷新');
    }catch(err){$('#modelCatalogStatus').textContent=err.message}
    finally{button.disabled=false;button.textContent='刷新模型列表'}
  });

}

function labelClauseText(clause){return [...(clause.text||'')];}
function labelSelToken(clauseId){const s=state.label.sel[clauseId];const clause=state.label.session?.clauses?.find(c=>String(c.id)===String(clauseId));if(!s||!clause)return '';return labelClauseText(clause).slice(s.a,s.b+1).join('').replace(/[\s，。！？、,.!?；;：:]/g,'');}
function labelClauseRow(clause){
  const d=state.label.decisions[clause.id]||{};
  const changed=d.label!==undefined&&d.label!==clause.usable;
  const s=state.label.sel[clause.id];
  const chars=labelClauseText(clause).map((ch,i)=>`<i class="lb-c${s&&i>=s.a&&i<=s.b?' on':''}" data-clause="${clause.id}" data-i="${i}">${ch===' '?'&nbsp;':escapeHtml(ch)}</i>`).join('');
  const token=labelSelToken(clause.id);
  const reason=clause.usable?'':`<span class="lb-reason">${escapeHtml(reasonLabels[clause.reason]||clause.reason||'')}</span>`;
  const hit=clause.hit?`<span class="lb-hit">命中「${escapeHtml(clause.hit)}」</span>`:'';
  const badge=changed?`<span class="lb-changed">已改判为${d.label?'合格':'不合格'}</span>`:'';
  return `<article class="lb-row${changed?' changed':''}" data-row="${clause.id}">
    <header><span class="lb-time">${(clause.start||0).toFixed(1)}–${(clause.end||0).toFixed(1)}s</span>${reason}${hit}${badge}</header>
    <p class="lb-text">${chars}</p>
    <footer><span class="lb-sel">圈词：${token?`<code>${escapeHtml(token)}</code>`:'<em>拖选文字</em>'}</span>
      <button class="button ghost small" data-label-toggle="${clause.id}">标为${clause.usable?'不合格':'合格'}</button>
      ${d.label!==undefined?`<button class="link-button" data-label-clear="${clause.id}">撤销改判</button>`:''}
    </footer></article>`;
}
function labelColumnsHtml(){
  const session=state.label.session;
  if(!session)return `<div class="empty">${icons.empty}<h3>尚未打开标注会话</h3><p>选择一段直播素材，跑一次 S1+S2，再人工核对粗筛结果。</p></div>`;
  const clauses=session.clauses||[];
  const ok=clauses.filter(c=>c.usable),bad=clauses.filter(c=>!c.usable);
  return `<div class="label-columns">
    <section class="panel"><div class="panel-head"><div><h2>S2 判合格</h2><p>${ok.length} 条 · 实际不该用就圈出误放行的词并标为不合格</p></div></div><div class="label-list" data-list="ok">${ok.map(labelClauseRow).join('')||'<p class="muted-empty">无</p>'}</div></section>
    <section class="panel"><div class="panel-head"><div><h2>S2 判不合格</h2><p>${bad.length} 条 · 实际可用就标为合格（默认移除命中词）</p></div></div><div class="label-list" data-list="bad">${bad.map(labelClauseRow).join('')||'<p class="muted-empty">无</p>'}</div></section>
  </div>`;
}
function labelPatchHtml(){
  const result=state.label.patch;
  if(!result)return '<p class="muted-empty">改判后点“生成补丁预览”，把人工结论翻译成词表增删。</p>';
  const patch=result.patch||{},un=patch.unresolved||[];
  const row=(title,arr)=>`<div class="info-item"><span>${title}</span><b>${arr&&arr.length?arr.map(x=>`<code>${escapeHtml(x)}</code>`).join(' '):'—'}</b></div>`;
  return `<div class="info-list">${row('新增硬禁词',patch.hard_add)}${row('移除硬禁词',patch.hard_remove)}${row('新增硬禁正则',patch.hard_regex_add)}${row('移除硬禁正则',patch.hard_regex_remove)}</div>
  ${un.length?`<div class="node-section-title"><b>无法自动成规</b><span>${un.length} 条</span></div><div class="label-list">${un.map(u=>`<article class="lb-row"><header><span class="lb-time">#${escapeHtml(u.id)}</span><span class="lb-reason">${escapeHtml(reasonLabels[u.reason]||u.reason||'')}</span></header><p class="lb-text">${escapeHtml(u.text)}</p><footer><span class="lb-sel">${escapeHtml(u.detail)}</span></footer></article>`).join('')}</div>`:''}
  ${result.applied?`<div class="service-warning"><b>补丁已入库并热加载</b><span>生效后硬禁词 ${result.applied.summary.hard} · 硬禁正则 ${result.applied.summary.hard_regex}（账号级基础词表 + 标注补丁）</span></div>`:''}`;
}
function labelProfileHtml(profile){
  const o=profile.overrides||{},s=profile.summary||{};
  return `<div class="info-list">
    <div class="info-item"><span>当前词表来源</span><code>${escapeHtml(s.profile||'通用默认（未加载覆盖）')}</code></div>
    <div class="info-item"><span>生效硬禁词 / 正则</span><b>${s.hard||0} / ${s.hard_regex||0}</b></div>
    <div class="info-item"><span>标注新增</span><b>${(o.hard_add||[]).map(x=>`<code>${escapeHtml(x)}</code>`).join(' ')||'—'}</b></div>
    <div class="info-item"><span>标注移除</span><b>${(o.hard_remove||[]).map(x=>`<code>${escapeHtml(x)}</code>`).join(' ')||'—'}</b></div>
  </div>`;
}
function paintLabelSelection(){
  const session=state.label.session;if(!session)return;
  $$('.lb-c').forEach(el=>{const s=state.label.sel[el.dataset.clause];el.classList.toggle('on',!!s&&+el.dataset.i>=s.a&&+el.dataset.i<=s.b)});
  $$('[data-row]').forEach(row=>{const id=row.dataset.row,span=row.querySelector('.lb-sel'),token=labelSelToken(id);if(span)span.innerHTML=`圈词：${token?`<code>${escapeHtml(token)}</code>`:'<em>拖选文字</em>'}`});
}
function bindLabelSelection(){
  let dragging=false,active=null;
  $$('.lb-c').forEach(el=>{
    el.addEventListener('mousedown',e=>{e.preventDefault();dragging=true;active=el.dataset.clause;const i=+el.dataset.i;state.label.sel[active]={a:i,b:i};paintLabelSelection()});
    el.addEventListener('mouseenter',()=>{if(!dragging||el.dataset.clause!==active)return;const s=state.label.sel[active];if(!s)return;let i=+el.dataset.i;if(i<s.a)s.a=i;else s.b=i;paintLabelSelection()});
  });
  document.addEventListener('mouseup',()=>{dragging=false;active=null});
}
function bindLabel(){
  $$('[data-label-toggle]').forEach(btn=>btn.addEventListener('click',async()=>{
    const id=btn.dataset.labelToggle,clause=state.label.session.clauses.find(c=>String(c.id)===String(id));if(!clause)return;
    const target=!clause.usable;
    const current=state.label.decisions[id];
    if(current&&current.label===target){delete state.label.decisions[id]}else{state.label.decisions[id]={label:target,tokens:labelSelToken(id)?[labelSelToken(id)]:[],regex:false}}
    state.label.patch=null;renderLabelRegions();await saveLabelDecisions();
  }));
  $$('[data-label-clear]').forEach(btn=>btn.addEventListener('click',async()=>{delete state.label.decisions[btn.dataset.labelClear];state.label.patch=null;renderLabelRegions();await saveLabelDecisions()}));
}
function renderLabelRegions(){
  const scroll={};$$('#labelColumns .label-list').forEach(el=>{if(el.dataset.list)scroll[el.dataset.list]=el.scrollTop});
  patchJobRegion('#labelColumns',labelColumnsHtml(),JSON.stringify([state.label.decisions,state.label.sel]));
  $$('#labelColumns .label-list').forEach(el=>{if(el.dataset.list&&scroll[el.dataset.list]!=null)el.scrollTop=scroll[el.dataset.list]});
  patchJobRegion('#labelPatch',labelPatchHtml(),JSON.stringify(state.label.patch));
  bindLabel();bindLabelSelection();
  const meta=$('#labelStats');if(meta){const changed=Object.keys(state.label.decisions).length;meta.textContent=`${changed} 条已改判`}
}
async function saveLabelDecisions(){
  const session=state.label.session;if(!session)return;
  try{await api(`/api/label/sessions/${session.id}`,{method:'PUT',body:JSON.stringify({decisions:state.label.decisions})})}catch(err){toast(err.message)}
}
async function renderLabel(){
  setCrumb('S2 标注');loading();
  const [sessions,profile]=await Promise.all([api('/api/label/sessions'),api('/api/label/profile')]);
  const session=state.label.session;
  app.innerHTML=`<div class="hero"><div><span class="eyebrow">S2 RULE TUNING</span><h1>S2 标注工作台</h1><p>对素材跑 S1+S2，人工核对粗筛结论；圈出判错的词，生成并应用词表补丁（仅作用于规则粗筛）。</p></div><div class="detail-actions"><button class="button ghost" id="labelDiscard">删除会话</button><button class="button primary" id="labelPreview">生成补丁预览</button><button class="button primary" id="labelApply">应用补丁</button></div></div>
  <div class="panel"><div class="panel-head"><div><h2>标注素材</h2><p id="labelStats">${session?`${session.id} · ${session.clauses.length} 条子句`:'选择直播素材开始'}</p></div><div class="label-source"><input id="labelSource" placeholder="选择视频或粘贴绝对路径" value="${session?escapeHtml(session.source_path):''}"><button class="button ghost small" id="labelBrowse">浏览</button><button class="button primary small" id="labelStart">开始标注</button></div></div>
    ${sessions.sessions.length?`<div class="label-sessions">历史会话：${sessions.sessions.slice(0,8).map(s=>`<button class="link-button" data-open-label="${escapeHtml(s.id)}">${escapeHtml(s.created_at||s.id)}（${s.clause_count}）</button>`).join('')}</div>`:''}
  </div>
  <div id="labelColumns">${labelColumnsHtml()}</div>
  <div class="panel"><div class="panel-head"><div><h2>规则补丁预览</h2><p>只把「人工圈词」翻译成词表增删，结构性命中不入规则</p></div></div><div id="labelPatch">${labelPatchHtml()}</div></div>
  <div class="panel"><div class="panel-head"><div><h2>当前生效词表</h2><p>补丁应用后立即热加载，直接影响后续 S2 粗筛</p></div></div><div id="labelProfile">${labelProfileHtml(profile)}</div></div>`;
  bindLabel();bindLabelSelection();
  $('#labelBrowse')?.addEventListener('click',async()=>{try{const r=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'video'})});if(!r.cancelled)$('#labelSource').value=r.path}catch(err){toast(err.message)}});
  $('#labelStart')?.addEventListener('click',async()=>{
    const source=$('#labelSource').value.trim();if(!source)return toast('请先选择素材');
    const btn=$('#labelStart');btn.disabled=true;btn.textContent='转写中…';
    try{const created=await api('/api/label/sessions',{method:'POST',body:JSON.stringify({source_path:source})});state.label={session:created,decisions:created.decisions||{},sel:{},patch:null};toast(`已生成 ${created.clauses.length} 条子句`);await renderLabel()}
    catch(err){toast(err.message)}finally{btn.disabled=false;btn.textContent='开始标注'}
  });
  $('#labelPreview')?.addEventListener('click',async()=>{
    if(!state.label.session)return toast('请先开始标注');
    try{state.label.patch=await api(`/api/label/sessions/${state.label.session.id}/patch`,{method:'POST',body:JSON.stringify({decisions:state.label.decisions,apply:false})});renderLabelRegions();const p=state.label.patch.patch;toast(`补丁：+${p.hard_add.length} / -${p.hard_remove.length}，${p.unresolved.length} 条待人工`)}catch(err){toast(err.message)}
  });
  $('#labelApply')?.addEventListener('click',async()=>{
    if(!state.label.session)return toast('请先开始标注');
    if(!confirm('将把补丁写入数据库并立即生效（账号级基础词表 + 标注补丁），影响后续 S2 粗筛。继续吗？'))return;
    try{state.label.patch=await api(`/api/label/sessions/${state.label.session.id}/patch`,{method:'POST',body:JSON.stringify({decisions:state.label.decisions,apply:true})});renderLabelRegions();const prof=await api('/api/label/profile');const box=$('#labelProfile');if(box)box.innerHTML=labelProfileHtml(prof);toast('补丁已应用')}catch(err){toast(err.message)}
  });
  $('#labelDiscard')?.addEventListener('click',async()=>{
    if(!state.label.session)return toast('没有可删除的会话');
    if(!confirm('仅删除这次标注会话，已应用的词表补丁不受影响。继续吗？'))return;
    try{await api(`/api/label/sessions/${state.label.session.id}`,{method:'DELETE'});state.label={session:null,decisions:{},sel:{},patch:null};toast('会话已删除');await renderLabel()}catch(err){toast(err.message)}
  });
  $$('[data-open-label]').forEach(btn=>btn.addEventListener('click',async()=>{try{const session=await api(`/api/label/sessions/${btn.dataset.openLabel}`);state.label={session,decisions:session.decisions||{},sel:{},patch:null};await renderLabel()}catch(err){toast(err.message)}}));
}

function syncDurationChips(){
  const minVal = $('#newJobForm [name="target_min"]')?.value;
  const maxVal = $('#newJobForm [name="target_max"]')?.value;
  $$('#durationPresets .preset-chip').forEach(chip => {
    if (chip.dataset.min === minVal && chip.dataset.max === maxVal) chip.classList.add('active');
    else chip.classList.remove('active');
  });
}

async function openNewJob(){
  $('#newJobError').textContent='';
  const minInput = $('#newJobForm [name="target_min"]');
  const maxInput = $('#newJobForm [name="target_max"]');
  if (minInput && !minInput.value) minInput.value = '70';
  if (maxInput && !maxInput.value) maxInput.value = '90';
  syncDurationChips();
  syncPipelineVersionUi();
  const exportInputs = [
    $('#newJobForm [name="export_dir"]'),
    $('#newJobForm [name="timeline_export_dir"]')
  ].filter(Boolean);
  if (exportInputs.some(input=>!input.value)) {
    try {
      const settings = await api('/api/settings?include_models=0');
      if (settings.export_dir) exportInputs.forEach(input=>{if(!input.value)input.value=settings.export_dir});
    }
    catch (err) {}
  }
  $('#newJobDialog').showModal();
}
function bindCommon(){
  $$('[data-new-job]').forEach(x=>x.addEventListener('click',openNewJob));
  $$('[data-open-job]').forEach(x=>x.addEventListener('click',()=>{location.hash=`#/jobs/${x.dataset.openJob}`}));
  $$('[data-open-folder]').forEach(x=>x.addEventListener('click',async e=>{
    e.stopPropagation();
    try{await api(`/api/jobs/${x.dataset.openFolder}/open-folder`,{method:'POST',body:'{}'});toast('已打开成片文件夹')}catch(err){toast(err.message)}
  }));
  $$('[data-restart-job]').forEach(x=>x.addEventListener('click',async e=>{
    e.stopPropagation();const jobId=x.dataset.restartJob,title=x.dataset.jobTitle||jobId;
    if(!confirm(`确定要重置任务“${title}”吗？此操作将清除全部执行进度与产物。`))return;
    try{await api(`/api/jobs/${jobId}/restart`,{method:'POST',body:'{}'});toast('任务已重置');route()}catch(err){toast(err.message)}
  }));
  $$('[data-delete-job]').forEach(x=>x.addEventListener('click',async e=>{
    e.stopPropagation();const jobId=x.dataset.deleteJob,title=x.dataset.jobTitle||jobId;
    if(!confirm(`确定要彻底删除任务“${title}”吗？此操作不可恢复。`))return;
    try{await api(`/api/jobs/${jobId}/delete`,{method:'POST',body:'{}'});toast('任务已删除');route()}catch(err){toast(err.message)}
  }));
  $$('[data-mark-delivered]').forEach(x=>x.addEventListener('click',async e=>{
    e.stopPropagation();
    try{await api(`/api/jobs/${x.dataset.markDelivered}/delivered`,{method:'POST',body:'{}'});toast('已标记为已剪辑');route()}catch(err){toast(err.message)}
  }));
}
async function route(){
  clearTimeout(state.poll);clearTimeout(state.aiPoll);const hash=location.hash||'#/dashboard';
  document.body.classList.toggle('draft-library-page',hash==='#/jianying');
  document.body.classList.toggle('queue-page',hash==='#/queue');
  document.body.classList.toggle('job-detail-page',hash.startsWith('#/jobs/'));
  document.body.classList.toggle('review-page',hash.startsWith('#/review'));
  if(!hash.startsWith('#/jobs/'))$('#jobControls').innerHTML='';
  if(!hash.startsWith('#/jianying')&&state.jianyingAbort){state.jianyingAbort.abort();state.jianyingAbort=null;}
  if(!hash.startsWith('#/review'))window.LiveCutReview?.unmount?.();
  try{
    if(hash==='#/cloud'){
      setCrumb('云端管理');
      app.innerHTML='<iframe title="LiveCut 云端管理" src="/cloud/index.html?desktop=1" style="width:100%;height:calc(100vh - 140px);border:0;border-radius:16px"></iframe>';
      return;
    }
    if(hash.startsWith('#/jobs/'))return await renderJob(hash.split('/')[2]);
    if(hash==='#/rules')return await window.renderRules();
    if(hash==='#/queue')return await renderQueue();
    if(hash==='#/jianying')return await renderJianyingDrafts(true);
    if(hash==='#/viral-v2')return await renderViralV2();
    if(hash==='#/smart-v3')return await window.renderSmartV3();
    if(hash==='#/label')return await renderLabel();
    if(hash==='#/skill'){location.replace('#/settings/skill');return;}
    if(hash==='#/mcp'){location.replace('#/settings/mcp');return;}
    if(hash==='#/vocab'){location.replace('#/settings/vocab');return;}
    if(hash.startsWith('#/settings'))return await renderSettingsPage(hash.split('/')[2]||'ai');
    if(hash.startsWith('#/editor'))return await window.LiveCutEditor.mount(app);
    if(hash.startsWith('#/review')){setCrumb('成品终审');return await window.LiveCutReview.mount(app);}
    if(hash==='#/postprocess'){setCrumb('视频后处理');return await window.LiveCutPostprocess.mount(app);}
    if(hash==='#/dedup-config'){setCrumb('去重配置');return await window.LiveCutDedupConfig.mount(app);}
    return await renderDashboard();
  }catch(e){app.innerHTML=`<div class="danger-box">${escapeHtml(e.message)}</div>`;}
}

$('#newJobButton').addEventListener('click',openNewJob);
$$('[data-close-new-job]').forEach(button=>button.addEventListener('click',()=>$('#newJobDialog').close()));
$('#newJobDialog').addEventListener('cancel',e=>{e.preventDefault();$('#newJobDialog').close()});
$('#newJobDialog').addEventListener('click',e=>{if(e.target===$('#newJobDialog'))$('#newJobDialog').close()});

function syncPipelineVersionUi(){
  const mode=$('input[name="job_mode_select"]:checked')?.value||'direct';
  const directVer=$('#directPipelineVersion')?.value||'direct_publish';
  const directClean=directVer==='clean_cut';
  const directDraftClean=directVer==='draft_clean';
  const directPublish=directVer==='direct_publish';
  const directProCut=directVer==='pro_cut';
  const directExport=$('#newJobForm [name="export_mode"]');
  if($('#directVersionHint')){
    $('#directVersionHint').style.display=(directClean||directProCut||directDraftClean||directPublish)?'block':'none';
    if(directPublish)$('#directVersionHint').textContent='AI 直发成片（目标 95–130s，硬下限 ≥90s）自动完成音频转写、文案与字幕校对、视觉巡检静音垫镜与发布质检门；绿灯直出成片 MP4 与剪映草稿，黄灯拦截并落草稿待复核。';
    else if(directDraftClean)$('#directVersionHint').textContent='AI 去杂底稿仅保留有效表达并直写剪映可编辑草稿，不渲染 MP4，快速出底稿。';
    else if(directProCut)$('#directVersionHint').textContent='选择 爆款精剪 自动启用共享缓存、黄金前 3 秒、防撞车、去水气口快剪（默认 55–120s 弹性上限，宁缺毋滥不硬凑）与去重后处理。';
    else if(directClean)$('#directVersionHint').textContent='纯净粗剪跳过 AI，复用 S1/S2 词表去杂与 0.5s 区间合并，固定输出合并版 MP4 并同步生成 SRT 字幕与 TXT 分段文案。';
  }
  if($('#directProductField'))$('#directProductField').style.display=directClean?'none':'grid';
  if($('#directDurationSection'))$('#directDurationSection').style.display=(directClean||directDraftClean)?'none':'grid';
  if(directExport){
    if(directClean||directDraftClean||directPublish)directExport.value='merge';
    directExport.disabled=(directClean||directDraftClean||directPublish);
  }

  const timelineVer=$('#timelinePipelineVersion')?.value||'direct_publish';
  const timelineClean=mode==='timeline'&&timelineVer==='clean_cut';
  const timelineDraftClean=mode==='timeline'&&timelineVer==='draft_clean';
  const timelineDirectPub=mode==='timeline'&&timelineVer==='direct_publish';
  const timelineProCut=mode==='timeline'&&timelineVer==='pro_cut';
  const timelineExport=$('#newJobForm [name="timeline_export_mode"]');
  if($('#timelineVersionHint')){
    $('#timelineVersionHint').style.display=(timelineClean||timelineProCut||timelineDraftClean||timelineDirectPub)?'block':'none';
    if(timelineDirectPub)$('#timelineVersionHint').textContent='AI 直发成片（目标 95–130s，硬下限 ≥90s）自动完成音频转写、文案与字幕校对、视觉巡检静音垫镜与发布质检门；绿灯直出成片 MP4 与剪映草稿，黄灯拦截并落草稿待复核。';
    else if(timelineDraftClean)$('#timelineVersionHint').textContent='AI 去杂底稿仅保留有效表达并直写剪映可编辑草稿，不渲染 MP4，快速出底稿。';
    else if(timelineProCut)$('#timelineVersionHint').textContent='选择 爆款精剪 自动预设 55–120s 弹性上限（干货多少出多少、不硬凑）并启用共享缓存、黄金前 3 秒与去重后处理。';
    else if(timelineClean)$('#timelineVersionHint').textContent='纯净粗剪跳过 AI，与 V1 共享 S1 转写缓存，固定输出合并版 MP4 并同步生成 SRT 字幕与 TXT 分段文案。';
  }
  if(mode==='timeline'){
    if($('#timelineProductField'))$('#timelineProductField').style.display=timelineClean?'none':'grid';
    if($('#timelineDurationSection'))$('#timelineDurationSection').style.display=(timelineClean||timelineDraftClean)?'none':'grid';
    if(timelineExport){
      if(timelineClean||timelineDraftClean||timelineDirectPub)timelineExport.value='merge';
      timelineExport.disabled=(timelineClean||timelineDraftClean||timelineDirectPub);
    }
  }
}

function setJobMode(mode){
  const isTimeline = mode === 'timeline';
  const isRemix = mode === 'remix';
  const usesTimeline = isTimeline || isRemix;
  const secDirect = $('#sectionDirectMode'), secTimeline = $('#sectionTimelineMode');
  if(secDirect) secDirect.style.display = usesTimeline ? 'none' : 'grid';
  if(secTimeline) secTimeline.style.display = usesTimeline ? 'grid' : 'none';
  if($('#timelineVersionField'))$('#timelineVersionField').style.display=isRemix?'none':'grid';
  if($('#timelineProductField'))$('#timelineProductField').style.display=isRemix?'none':'grid';
  if($('#timelineExportModeField'))$('#timelineExportModeField').style.display=isRemix?'none':'grid';
  if($('#timelineDurationSection'))$('#timelineDurationSection').style.display=isRemix?'none':'grid';
  if($('#remixOptions'))$('#remixOptions').style.display=isRemix?'grid':'none';
  if($('#timelineSectionTitle'))$('#timelineSectionTitle').textContent=isRemix?'同商品成片集合时间线':'剪映虚拟时间线';
  if($('#timelineSectionHint'))$('#timelineSectionHint').textContent=isRemix?'选择已经汇总多个已发布成片片段的剪映时间线':'选择剪映草稿目录、draft_content.json 或时间线 JSON';
  if($('#timelineFileHint'))$('#timelineFileHint').textContent=isRemix?'每个现有剪映片段保持完整，只依据口播文字去重与重排。':'AI 仅在剪映保留的 30–40 分钟内分析，底层原素材文件自动隐藏。';
  if($('#timelineTitleInput')){
    const input=$('#timelineTitleInput');
    input.placeholder=isRemix?'留空则使用“时间线标题_成片重组”':'留空则使用时间线标题（如：F家限定 / 时间线01）';
    if(input.dataset.userEdited!=='true'&&input.value){
      if(isRemix&&!input.value.endsWith('_成片重组'))input.value=`${stripDraftVersionSuffix(input.value)}_成片重组`;
      if(!isRemix){
        const plain=input.value.endsWith('_成片重组')?input.value.slice(0,-5):input.value;
        input.value=applyDraftVersionSuffix(plain,$('#timelinePipelineVersion')?.value||'v1',{replaceUnversioned:true});
      }
    }
  }
  if($('#timelineTitleHint'))$('#timelineTitleHint').textContent=isRemix?'生成新的 MP4 成片，不修改原集合时间线。':'最终输出为“成片名称.mp4”。';
  syncPipelineVersionUi();
}
$$('input[name="job_mode_select"]').forEach(radio => radio.addEventListener('change', e => {
  setJobMode(e.target.value);
  $('#newJobError').textContent = '';
}));
$('#directPipelineVersion')?.addEventListener('change', syncPipelineVersionUi);
$('#timelinePipelineVersion')?.addEventListener('change', syncPipelineVersionUi);

async function inspectTimeline(path){
  if(!path) return;
  const resultBox = $('#timelineInspectResult');
  const titleInput = $('#timelineTitleInput');
  const error = $('#newJobError');
  try {
    const data = await api('/api/timeline/inspect', {method:'POST', body: JSON.stringify({path})});
    resultBox.innerHTML = `<div class="timeline-inspect-head"><span class="timeline-inspect-title">${escapeHtml(data.title)}</span><span class="timeline-inspect-badge">${escapeHtml(data.duration_text)} · ${data.segment_count} 个片段</span></div><div class="timeline-inspect-meta">底层素材：${data.source_count} 个文件（对 AI 与成片展示隐藏）</div>`;
    resultBox.style.display = 'grid';
    const mode=$('input[name="job_mode_select"]:checked')?.value||'direct';
    if(titleInput && titleInput.dataset.userEdited !== 'true'){
      const timelineVer=$('#timelinePipelineVersion')?.value||'v1';
      titleInput.value = mode==='remix'?`${data.title}_成片重组`:applyDraftVersionSuffix(data.title,timelineVer,{replaceUnversioned:true});
    }
    error.textContent = '';
  } catch(err) {
    resultBox.style.display = 'none';
    error.textContent = err.message;
  }
}

function timelineOptionLabel(item){
  const speeds=(item.speeds||[]).map(x=>`${x}x`).join('/');
  return `${item.name} · ${item.duration_text} · ${item.segment_count} 个片段${speeds?` · ${speeds}`:''}`;
}

async function loadTimelineChoices(path){
  if(!path)return;
  const input=$('#timelineDraftInput');
  const selector=$('#timelineSelect');
  const field=$('#timelineSelectorField');
  input.dataset.selectedPath='';
  try{
    const listing=await api('/api/timeline/list',{method:'POST',body:JSON.stringify({path})});
    const timelines=listing.timelines||[];
    selector.innerHTML='';
    timelines.forEach(item=>{
      const option=document.createElement('option');
      option.value=item.path;
      option.textContent=timelineOptionLabel(item);
      option.dataset.timelineId=item.timeline_id;
      selector.appendChild(option);
    });
    const strategy=input.dataset.selectStrategy;
    const selected=strategy==='longest'
      ? timelines.reduce((best,item)=>!best||Number(item.timeline_duration||0)>Number(best.timeline_duration||0)?item:best,null)
      : timelines.find(item=>item.selected)||timelines.find(item=>item.active)||timelines[0];
    if(!selected)throw new Error('草稿中没有找到可用时间线');
    selector.value=selected.path;
    input.dataset.selectedPath=selected.path;
    field.style.display=timelines.length>1?'grid':'none';
    await inspectTimeline(selected.path);
  }catch(err){
    field.style.display='none';
    selector.innerHTML='';
    input.dataset.selectedPath=path;
    await inspectTimeline(path);
  }
}

async function openNewJobForDraft(draft,defaults={}){
  await openNewJob();
  const radio=$('input[name="job_mode_select"][value="timeline"]');
  if(radio)radio.checked=true;
  setJobMode('timeline');
  const input=$('#timelineDraftInput'),title=$('#timelineTitleInput');
  const version=state.draftLibrary.pipelineVersion||'direct_publish';
  const suggested=suggestedTitleForDraft(draft,version);
  input.value=draft.path;
  input.dataset.selectStrategy='longest';
  if($('#timelinePipelineVersion'))$('#timelinePipelineVersion').value=version;
  title.value=suggested;
  title.dataset.userEdited='true';
  title.dataset.autoTitle='true';
  title.dataset.draftName=draft.name;
  $('#newJobForm [name="timeline_target_min"]').value=String(version==='direct_publish'?95:(version==='pro_cut'?55:(defaults.target_min||120)));
  $('#newJobForm [name="timeline_target_max"]').value=String(version==='direct_publish'?130:(version==='pro_cut'?120:(defaults.target_max||180)));
  $('#newJobForm [name="timeline_export_dir"]').value=defaults.export_dir||'D:\\切片\\袁艺灵\\AI粗筛视频';
  $('#newJobForm [name="timeline_export_mode"]').value=defaults.export_mode||'segments';
  syncTimelineDurationChips();
  syncPipelineVersionUi();
  await loadTimelineChoices(draft.path);
  title.value=suggestedTitleForDraft(draft,$('#timelinePipelineVersion')?.value||version);
}

$('#newJobForm [name="title"]')?.addEventListener('input',e=>{e.target.dataset.userEdited=e.target.value?'true':''});
$('#timelineTitleInput')?.addEventListener('input', e=>{e.target.dataset.userEdited=e.target.value?'true':'';e.target.dataset.autoTitle='';});
$('#timelineDraftInput')?.addEventListener('change', e=>loadTimelineChoices(e.target.value.trim()));
$('#timelineSelect')?.addEventListener('change',e=>{
  const input=$('#timelineDraftInput');
  input.dataset.selectedPath=e.target.value;
  inspectTimeline(e.target.value);
});

$$('#durationPresets .preset-chip').forEach(chip => {
  chip.addEventListener('click', () => {
    const minInput = $('#newJobForm [name="target_min"]');
    const maxInput = $('#newJobForm [name="target_max"]');
    if (minInput) minInput.value = chip.dataset.min;
    if (maxInput) maxInput.value = chip.dataset.max;
    syncDurationChips();
  });
});
$('#newJobForm [name="target_min"]')?.addEventListener('input', syncDurationChips);
$('#newJobForm [name="target_max"]')?.addEventListener('input', syncDurationChips);
$('#directPipelineVersion')?.addEventListener('change', e => {
  const ver = e.target.value;
  const minInput = $('#newJobForm [name="target_min"]');
  const maxInput = $('#newJobForm [name="target_max"]');
  if (minInput && maxInput) {
    minInput.value = ver === 'direct_publish' ? '95' : (ver === 'pro_cut' ? '55' : '70');
    maxInput.value = ver === 'direct_publish' ? '130' : (ver === 'pro_cut' ? '120' : '90');
    syncDurationChips();
  }
});
$('#timelinePipelineVersion')?.addEventListener('change', e => {
  const version = e.target.value;
  const minInput = $('#newJobForm [name="timeline_target_min"]');
  const maxInput = $('#newJobForm [name="timeline_target_max"]');
  if (minInput && maxInput) {
    minInput.value = version === 'direct_publish' ? '95' : (version === 'pro_cut' ? '55' : '70');
    maxInput.value = version === 'direct_publish' ? '130' : (version === 'pro_cut' ? '120' : '90');
    syncTimelineDurationChips();
  }
  const mode = $('input[name="job_mode_select"]:checked')?.value || 'direct';
  const titleInput = $('#timelineTitleInput');
  if (mode === 'timeline' && titleInput && titleInput.value.trim()) {
    titleInput.value = applyDraftVersionSuffix(titleInput.value, version, { replaceUnversioned: true });
  }
});

function syncTimelineDurationChips(){
  const min=$('#newJobForm [name="timeline_target_min"]')?.value;
  const max=$('#newJobForm [name="timeline_target_max"]')?.value;
  $$('#timelineDurationPresets .preset-chip').forEach(c=>c.classList.toggle('active',c.dataset.min===min&&c.dataset.max===max));
}
$$('#timelineDurationPresets .preset-chip').forEach(chip => {
  chip.addEventListener('click', () => {
    $('#newJobForm [name="timeline_target_min"]').value = chip.dataset.min;
    $('#newJobForm [name="timeline_target_max"]').value = chip.dataset.max;
    syncTimelineDurationChips();
  });
});
$('#newJobForm [name="timeline_target_min"]')?.addEventListener('input', syncTimelineDurationChips);
$('#newJobForm [name="timeline_target_max"]')?.addEventListener('input', syncTimelineDurationChips);

$('#pickTimelineButton')?.addEventListener('click', async e=>{
  const button=e.currentTarget, input=$('#timelineDraftInput');
  button.disabled=true;button.textContent='选择中…';$('#newJobError').textContent='';
  try{
    const result=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'timeline'})});
    if(result.cancelled) return;
    input.value = result.path;
    await loadTimelineChoices(result.path);
  } catch(err){$('#newJobError').textContent=err.message}
  finally{button.disabled=false;button.textContent='浏览草稿';}
});
$('#timelineFileDrop')?.addEventListener('click', e=>{if(!e.target.closest('#pickTimelineButton'))$('#pickTimelineButton').click();});

$('#pickSourceButton').addEventListener('click',async e=>{
  const button=e.currentTarget,source=$('#newJobForm [name="source_path"]'),title=$('#newJobForm [name="title"]');
  button.disabled=true;button.textContent='选择中…';$('#newJobError').textContent='';
  try{const result=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'video'})});if(result.cancelled)return;source.value=result.path;if(title.dataset.userEdited!=='true')title.value=result.name;}
  catch(err){$('#newJobError').textContent=err.message}finally{button.disabled=false;button.textContent='浏览';}
});
$('#fileDrop').addEventListener('click',e=>{if(!e.target.closest('#pickSourceButton'))$('#pickSourceButton').click()});

$('#pickExportButton').addEventListener('click',async e=>{
  const button=e.currentTarget,input=$('#newJobForm [name="export_dir"]');
  button.disabled=true;button.textContent='选择中…';$('#newJobError').textContent='';
  try{const result=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'dir'})});if(result.cancelled)return;input.value=result.path;}
  catch(err){$('#newJobError').textContent=err.message}finally{button.disabled=false;button.textContent='选择文件夹';}
});
$('#exportDrop').addEventListener('click',e=>{if(!e.target.closest('#pickExportButton'))$('#pickExportButton').click()});

$('#pickTimelineExportButton')?.addEventListener('click',async e=>{
  const button=e.currentTarget,input=$('#newJobForm [name="timeline_export_dir"]');
  button.disabled=true;button.textContent='选择中…';$('#newJobError').textContent='';
  try{const result=await api('/api/files/pick',{method:'POST',body:JSON.stringify({kind:'dir'})});if(result.cancelled)return;input.value=result.path;}
  catch(err){$('#newJobError').textContent=err.message}finally{button.disabled=false;button.textContent='选择文件夹';}
});
$('#timelineExportDrop')?.addEventListener('click',e=>{if(!e.target.closest('#pickTimelineExportButton'))$('#pickTimelineExportButton').click()});

$('#newJobForm').addEventListener('submit',async e=>{
  e.preventDefault();const submit=$('#createJobSubmit'),error=$('#newJobError');submit.disabled=true;submit.textContent='正在创建…';error.textContent='';
  try{
    const mode = $('input[name="job_mode_select"]:checked')?.value || 'direct';
    let payload;
    if (mode === 'timeline' || mode === 'remix') {
      const timelineInput = $('#timelineDraftInput');
      const draftPath = timelineInput?.dataset.selectedPath || timelineInput?.value.trim();
      if(!draftPath){ error.textContent = '请选择剪映草稿目录或时间线 JSON'; submit.disabled=false; submit.textContent='加入队列'; return; }
      const title = $('#timelineTitleInput')?.value.trim();
      if(mode==='remix'){
        payload={
          job_type:'remix',draft_path:draftPath,title:title,
          export_mode:'merge',export_dir:$('#newJobForm [name="timeline_export_dir"]')?.value||'',
          dedupe_strength:$('#newJobForm [name="remix_dedupe_strength"]')?.value||'standard'
        };
      }else{
        const pipelineVersion = $('#timelinePipelineVersion')?.value || 'direct_publish';
        const isCleanCut = pipelineVersion === 'clean_cut';
        const isNoTarget = ['clean_cut', 'draft_clean'].includes(pipelineVersion);
        const isMergeOnly = ['clean_cut', 'draft_clean', 'direct_publish'].includes(pipelineVersion);
        const targetMin = parseFloat($('#newJobForm [name="timeline_target_min"]')?.value) || (pipelineVersion === 'direct_publish' ? 95 : (pipelineVersion === 'pro_cut' ? 55 : 70));
        const targetMax = parseFloat($('#newJobForm [name="timeline_target_max"]')?.value) || (pipelineVersion === 'direct_publish' ? 130 : (pipelineVersion === 'pro_cut' ? 120 : 90));
        if (!isNoTarget && targetMin <= 0) throw new Error('最短时长必须大于 0 秒');
        if (!isNoTarget && targetMax < targetMin) throw new Error('最长时长不能小于最短时长');
        const submittedTitle = title ? applyDraftVersionSuffix(title, pipelineVersion) : '';
        payload = {
          job_type: 'timeline',
          pipeline_version: pipelineVersion,
          draft_path: draftPath,
          title: submittedTitle,
          draft_name: $('#timelineTitleInput')?.dataset.draftName || '',
          auto_title: $('#timelineTitleInput')?.dataset.autoTitle === 'true',
          product_name: isCleanCut ? '' : ($('#newJobForm [name="timeline_product_name"]')?.value || ''),
          export_mode: isMergeOnly ? 'merge' : ($('#newJobForm [name="timeline_export_mode"]')?.value || 'merge'),
          export_dir: $('#newJobForm [name="timeline_export_dir"]')?.value || '',
          target_min: isNoTarget ? undefined : targetMin,
          target_max: isNoTarget ? undefined : targetMax,
          target_seconds: isNoTarget ? '' : `${targetMin}-${targetMax}`
        };
      }
    } else {
      const f=new FormData(e.target);
      const sourcePath = f.get('source_path')?.trim();
      if(!sourcePath){ error.textContent = '请选择视频或粘贴绝对路径'; submit.disabled=false; submit.textContent='加入队列'; return; }
      const pipelineVersion = $('#directPipelineVersion')?.value || String(f.get('pipeline_version') || 'direct_publish');
      const isCleanCut = pipelineVersion === 'clean_cut';
      const isNoTarget = ['clean_cut', 'draft_clean'].includes(pipelineVersion);
      const isMergeOnly = ['clean_cut', 'draft_clean', 'direct_publish'].includes(pipelineVersion);
      const targetMin = parseFloat(f.get('target_min')) || (pipelineVersion === 'direct_publish' ? 95 : (pipelineVersion === 'pro_cut' ? 55 : 70));
      const targetMax = parseFloat(f.get('target_max')) || (pipelineVersion === 'direct_publish' ? 130 : (pipelineVersion === 'pro_cut' ? 120 : 90));
      if (!isNoTarget && targetMin <= 0) throw new Error('最短时长必须大于 0 秒');
      if (!isNoTarget && targetMax < targetMin) throw new Error('最长时长不能小于最短时长');
      payload = {
        job_type: 'direct',
        pipeline_version: pipelineVersion,
        source_path: sourcePath,
        title: f.get('title')||'',
        product_name: isCleanCut ? '' : (f.get('product_name')||''),
        export_mode: isMergeOnly ? 'merge' : ($('#newJobForm [name="export_mode"]')?.value || 'merge'),
        export_dir: f.get('export_dir')||'',
        target_min: isNoTarget ? undefined : targetMin,
        target_max: isNoTarget ? undefined : targetMax,
        target_seconds: isNoTarget ? '' : `${targetMin}-${targetMax}`
      };
    }
    const data=await api('/api/jobs',{method:'POST',body:JSON.stringify(payload)});
    $('#newJobDialog').close();
    e.target.reset();
    if($('#directPipelineVersion')) $('#directPipelineVersion').value = 'direct_publish';
    if($('#timelinePipelineVersion')) $('#timelinePipelineVersion').value = 'direct_publish';
    $('#newJobForm [name="target_min"]').value = '95';
    $('#newJobForm [name="target_max"]').value = '130';
    $('#newJobForm [name="timeline_target_min"]').value = '95';
    $('#newJobForm [name="timeline_target_max"]').value = '130';
    syncDurationChips();
    syncTimelineDurationChips();
    $('#newJobForm [name="title"]').dataset.userEdited='';
    if($('#timelineTitleInput')) $('#timelineTitleInput').dataset.userEdited='';
    if($('#timelineTitleInput')) { $('#timelineTitleInput').dataset.autoTitle=''; $('#timelineTitleInput').dataset.draftName=''; }
    if($('#timelineInspectResult')) $('#timelineInspectResult').style.display='none';
    if($('#timelineSelectorField')) $('#timelineSelectorField').style.display='none';
    if($('#timelineSelect')) $('#timelineSelect').innerHTML='';
    if($('#timelineDraftInput')) $('#timelineDraftInput').dataset.selectedPath='';
    if($('#timelineDraftInput')) $('#timelineDraftInput').dataset.selectStrategy='';
    setJobMode('direct');
    location.hash=`#/jobs/${data.id}`;
    toast('任务已加入队列');
  }
  catch(err){error.textContent=err.message}
  finally{submit.disabled=false;submit.textContent='加入队列';}
});
$('#previewDialog .preview-close').addEventListener('click',()=>{$('#previewDialog video')?.pause();$('#previewDialog').close()});
$('#menuButton').addEventListener('click',()=>$('.sidebar').classList.toggle('open'));
document.addEventListener('keydown',e=>{if(e.key==='Escape')$('.sidebar').classList.remove('open')});
document.addEventListener('pointerdown',e=>{if(!e.target.closest('.sidebar,#menuButton,#draftMenu,#queueMenu'))$('.sidebar').classList.remove('open')});
window.addEventListener('hashchange',()=>{$('.sidebar').classList.remove('open');route()});
setInterval(()=>{$('#clock').textContent=new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(new Date());updateLiveTimes()},1000);
api('/api/health').then(x=>$('#systemVersion').textContent=`v${x.version} · 已连接`).catch(()=>{$('#systemVersion').textContent='请重启本地服务';$('.system-card b').textContent='本地服务未连接';$('.system-card').classList.add('offline')});
route();


async function setupAIConnection(modelOpts) {
  const error = $('#aiConnectionError');
  const show = message => { if (error?.isConnected) error.textContent = message; };
  const refresh = async (fill=false) => {
    const connection = await api('/api/ai/access');
    if (!$('#codexConnection')) return;
    $('#codexConnection').parentElement.dataset.state=connection.codex.logged_in?'ready':'idle';
    $('#apiKeyState').parentElement.dataset.state=connection.api.api_key_configured?'ready':'idle';
    $('#codexConnection').textContent = connection.codex.logged_in ? '已登录' : connection.codex.available ? '尚未登录' : '未找到内置 Codex 工具';
    $('#codexLogin').disabled = !connection.codex.available || connection.codex.login.status === 'waiting';
    $('#codexCancel').disabled = connection.codex.login.status !== 'waiting';
    $('#codexLogout').disabled = !connection.codex.logged_in;
    $('#codexLoginMessage').textContent = connection.codex.login.message || '';
    const link = $('#codexLoginLink'); link.hidden = !connection.codex.login.url;
    if (connection.codex.login.url) link.href = connection.codex.login.url;
    $('#apiKeyState').textContent = connection.api.api_key_configured ? '已有密钥；测试连接会发起一次小请求。' : '尚未配置密钥';
    if (fill) {
      $('#aiConnectionForm [name="base_url"]').value = connection.api.base_url || '';
      $('#aiConnectionForm [name="model"]').value = connection.api.model || '';
    }
    if (connection.codex.login.status === 'success' && connection.provider === 'codex') {
      $('#aiProvider').value = 'codex'; $('#aiModel').innerHTML = modelOpts('codex', 'auto');
    }
    clearTimeout(state.aiPoll);
    if (connection.codex.login.status === 'waiting') state.aiPoll = setTimeout(() => refresh().catch(e=>show(e.message)), 2000);
  };
  const action = async (path, button) => {
    button.disabled = true; show('');
    try { await api(path, {method:'POST', body:'{}'}); await refresh(); }
    catch(e) { show(e.message); if (button.isConnected) button.disabled = false; }
    finally { if (button.isConnected && button.id !== 'codexLogin') button.disabled = false; }
  };
  $('#codexLogin').onclick = e => action('/api/ai/codex/login', e.currentTarget);
  $('#codexCancel').onclick = e => action('/api/ai/codex/cancel', e.currentTarget);
  $('#codexLogout').onclick = e => action('/api/ai/codex/logout', e.currentTarget);
  $('#testAI').onclick = async e => {
    const button = e.currentTarget; button.disabled = true; show('正在测试连接…');
    try { const result = await api('/api/ai/test', {method:'POST',body:'{}'}); show(result.message); }
    catch(e) { show(e.message); } finally { button.disabled = false; }
  };
  $('#clearAIKey').onclick = async e => {
    if (!confirm('删除本机保存的 API Key？')) return;
    await action('/api/ai/key/clear', e.currentTarget);
  };
  $('#aiConnectionForm').onsubmit = async e => {
    e.preventDefault(); const form = e.currentTarget; const button = form.querySelector('[type="submit"]');
    button.disabled = true; show('');
    try {
      await api('/api/ai/config', {method:'POST',body:JSON.stringify(Object.fromEntries(new FormData(form)))});
      form.querySelector('[name="api_key"]').value = '';
      toast('已保存，当前剪辑使用 API 模型');
      await renderSettingsPage('ai');
    } catch(e) { show(e.message); } finally { button.disabled = false; }
  };
  try { await refresh(true); } catch(e) { show(e.message); }
}

async function renderSettingsPage(tab='ai') {
  clearTimeout(state.aiPoll);
  const tabs={ai:'AI 配置',vocab:'词表结界',runtime:'运行环境',skill:'Skill 管理',mcp:'MCP 接入',editor:'剪辑与导出',desktop:'桌面应用'};
  if(!tabs[tab])tab='ai';
  if(tab==='vocab'&&window.renderVocabSanctum)await window.renderVocabSanctum(app);
  else if(tab==='skill')await renderSkill();
  else if(tab==='mcp')await renderMcp();
  else if(tab==='editor'&&window.LiveCutEditor)await window.LiveCutEditor.settings(app);
  else if(tab==='desktop') {
    app.innerHTML='<div class="hero"><div><h1>桌面应用</h1><p>LiveCut 支持 Windows 和 macOS，本地素材与项目保存在本机。</p></div></div><div class="panel" id="desktopInfo"></div>';
    const info=window.livecutDesktop?await window.livecutDesktop.info():null;
    $('#desktopInfo').textContent=info?`LiveCut ${info.version} · ${info.platform} · 工作目录：${info.workspace}`:'当前通过浏览器访问。桌面版本使用同一套剪辑项目与本地服务。';
    if(info){const button=document.createElement('button');button.className='button ghost';button.textContent='切换工作目录并重启';button.onclick=()=>window.livecutDesktop.changeWorkspace();$('#desktopInfo').append(document.createElement('br'),button);}
  } else {
    await renderSettings(tab);
  }
  setCrumb(tab==='vocab'?'词表结界 · 禁用/放行词':'系统设置');
  const nav=document.createElement('nav');nav.className='settings-tabs';nav.setAttribute('aria-label','系统设置分类');
  nav.innerHTML=Object.entries(tabs).map(([id,label])=>`<a class="tab-button ${tab===id?'active':''}" href="#/settings/${id}" ${tab===id?'aria-current="page"':''}>${label}</a>`).join('');
  const slot=$('#settingsNavSlot');
  if(slot)slot.replaceWith(nav);else app.prepend(nav);
}
