'use strict';
// Slim L0 read-only external directory onboarding & L0 -> L1 Loop upgrade UI.
const companionCache={outlets:null};

function inlineSparklineSVG(spark){
  const vals=spark?.values;
  if(!Array.isArray(vals)||vals.length<2)return '';
  const w=88,h=24,pad=2;
  const min=Math.min(...vals),max=Math.max(...vals),span=(max-min)||1;
  const pts=vals.map((v,i)=>{
    const x=pad+(i/(vals.length-1))*(w-pad*2);
    const y=h-pad-((v-min)/span)*(h-pad*2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  return `<svg class="inline-sparkline" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true"><polyline fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" points="${pts}"/></svg>`;
}

function populateGenericOutletSelect(selectEl,selected='workspace'){
  if(!selectEl)return;
  const list=unifiedNotificationOutlets(companionCache.outlets||notificationChannels);
  const opts=[{id:'workspace',label:'仅平台站内记录'},...list.filter(o=>o.id!=='workspace')];
  selectEl.innerHTML=opts.map(o=>`<option value="${esc(o.id)}" ${o.id===selected?'selected':''}>${esc(o.label)}</option>`).join('');
}

async function openCompanionAddDialog(){
  await loadNotificationChannels().catch(()=>{});
  companionCache.outlets=notificationChannels;
  $('companion-add-form')?.reset();
  if($('companion-add-preview')){$('companion-add-preview').hidden=true;$('companion-add-preview').innerHTML='';}
  if($('companion-add-error')){$('companion-add-error').hidden=true;$('companion-add-error').textContent='';}
  populateGenericOutletSelect($('companion-add-outlet'),'workspace');
  $('companion-add-dialog')?.showModal();
}

async function openTopicSubscribeDialog(targetId){
  await loadNotificationChannels().catch(()=>{});
  companionCache.outlets=notificationChannels;
  let topic=null;
  try{topic=await api('topics/'+encodeURIComponent(targetId));}catch{}
  const sub=topic?.subscription||{};
  $('companion-sub-id').value=targetId;
  populateGenericOutletSelect($('companion-sub-outlet'),sub.route||'workspace');
  if($('companion-sub-preset'))$('companion-sub-preset').value=sub.preset==='stop_loss'?'stop_loss':'core';
  if($('companion-sub-highlight'))$('companion-sub-highlight').checked=Boolean(sub.highlight);
  if($('companion-sub-test-status'))$('companion-sub-test-status').hidden=true;
  if($('companion-sub-error')){$('companion-sub-error').hidden=true;$('companion-sub-error').textContent='';}
  $('companion-sub-dialog')?.showModal();
}

async function triggerDraftL1Loop(targetId,btn=null){
  if(btn)btn.disabled=true;
  try{
    const res=await api('companions/'+encodeURIComponent(targetId)+'/draft-loop',{include_review:true,max_retries:2});
    toast(`已生成可编辑 L1 Loop 草稿（内置 ${res.max_retries} 次自动重试，沿用原 Timeline）`);
    await loadCatalog({includeEvals:false}).catch(()=>{});
    await navigateTo({type:'editor',id:res.draft_id});
  }finally{
    if(btn)btn.disabled=false;
  }
}

async function showCompanionPage(route){
  const id=route.id;
  if(!id)return;
  $('companion-detail-content').innerHTML='<p class="empty-inline">正在读取 L0 外部目录状态…</p>';
  try{
    const topic=await api('topics/'+encodeURIComponent(id));
    if(page!=='companion'||activeRoute.id!==id)return;
    $('companion-page-title').textContent=topic.title||id;
    const extLink=topic.external_ref?.url?`<a class="tag-chip tag-chip-sm" href="${esc(topic.external_ref.url)}" target="_blank" rel="noopener noreferrer">↗ ${esc(topic.external_ref.label||topic.external_ref.system||'外部链接')}</a>`:'';
    $('companion-page-meta').innerHTML=`<span class="topic-source-badge is-readonly">L0 只读伴随 · ${esc(topic.probe_label||'外部目录')}</span>
      ${topic.probe_plugin?`<span class="tag-chip tag-chip-sm">探针插件: ${esc(topic.probe_plugin)}</span>`:''}
      ${topic.owner?`<span class="small muted">负责人 · ${esc(topic.owner)}</span>`:''}
      ${extLink}
      <code class="small muted">${esc(topic.path||'')}</code>`;
    const compId=topic.companion_id||id;
    $('companion-page-toolbar').innerHTML=`
      <button type="button" class="btn-ghost" data-companion-sync="${esc(compId)}">刷新扫描</button>
      <button type="button" class="btn-ghost" data-topic-subscribe="${esc(topic.timeline_id||compId)}">通知设置</button>
      <button type="button" class="primary l1-upgrade-btn" data-draft-l1-loop="${esc(compId)}">✦ 一键转为可编辑 L1 Loop 草稿</button>
      <button type="button" class="danger-quiet" data-companion-delete="${esc(compId)}">取消接入</button>`;

    const metricHtml=topic.primary_metric
      ?`<div class="companion-metric-hero"><div><small class="muted">${esc(topic.primary_metric.name)}</small><strong>${esc(topic.primary_metric.value)}</strong></div>${inlineSparklineSVG(topic.sparkline)}</div>`
      :'';
    const incHtml=(topic.incidents||[]).length
      ?`<section class="overview-panel triage-bucket is-bucket-attention"><header><h3>当前异常与止损提示</h3><button type="button" class="primary l1-upgrade-btn" data-draft-l1-loop="${esc(compId)}">转 L1 开启自动失败重试 →</button></header><ul class="triage-list">${topic.incidents.map(inc=>`<li class="triage-card is-attention"><div class="triage-diagnosis-line">🔴 [${esc(inc.event_kind||inc.kind||'fault')}] ${esc(inc.summary||'异常')}</div>${inc.excerpt?`<pre class="companion-log-pre">${esc(inc.excerpt)}</pre>`:''}</li>`).join('')}</ul></section>`
      :'';
    const roundsHtml=(topic.rounds||[]).length
      ?`<section class="overview-panel"><header><h3>历史轮次 (${topic.rounds.length})</h3></header><div class="metric-matrix"><table><thead><tr><th>轮次</th><th>状态</th><th>指标</th><th>摘要</th></tr></thead><tbody>${topic.rounds.map(r=>`<tr><td><strong>${esc(r.label||r.id)}</strong></td><td>${badge(r.status)}</td><td>${r.metric!=null?esc(r.metric):'—'}</td><td class="small muted">${esc(r.summary||'—')}</td></tr>`).join('')}</tbody></table></div></section>`
      :'';
    const delivHtml=(topic.deliverables||[]).length
      ?`<section class="overview-panel"><header><h3>已发现产物</h3></header><ul>${topic.deliverables.map(d=>`<li><strong>${esc(d.label)}</strong> · <code class="small">${esc(d.path)}</code></li>`).join('')}</ul></section>`
      :'';
    const logHtml=topic.log_excerpt
      ?`<section class="overview-panel"><header><h3>最新日志尾段</h3></header><pre class="companion-log-pre">${esc(topic.log_excerpt)}</pre></section>`
      :'';

    $('companion-detail-content').innerHTML=`
      <section class="overview-panel companion-l0-banner">
        <div class="companion-summary-row">
          <div>${badge(topic.status)} <strong style="margin-left:6px">${esc(topic.headline||'已接入只读观测')}</strong>
            <p class="small muted" style="margin-top:6px">L0 仅只读观测不干扰原进程。升级为 L1 Loop 后将<strong>沿用同一条 Timeline（历史零丢失）</strong>，内置确定性失败重试/续跑，并自动沉淀可离线 A/B 回放的执行轨迹。</p>
          </div>
          ${metricHtml}
        </div>
      </section>
      ${incHtml}${roundsHtml}${delivHtml}${logHtml}`;
  }catch(error){
    $('companion-detail-content').innerHTML=`<p class="notice">无法读取外部实验详情 · ${esc(error.message)}</p>`;
  }
}

async function refreshCompanionPage(){
  if(page==='companion'&&activeRoute.id)await showCompanionPage(activeRoute);
}

document.addEventListener('click',event=>safely(async()=>{
  const btn=event.target.closest('button');if(!btn)return;
  const d=btn.dataset;
  if(btn.id==='companion-add-from-tasks'||d.companionNew!==undefined){await openCompanionAddDialog();return;}
  if(d.topicSubscribe||d.companionSubscribe){await openTopicSubscribeDialog(d.topicSubscribe||d.companionSubscribe);return;}
  if(d.draftL1Loop){await triggerDraftL1Loop(d.draftL1Loop,btn);return;}
  if(d.companionSync){
    btn.disabled=true;
    try{await api('companions/'+encodeURIComponent(d.companionSync)+'/sync',{});toast('已刷新扫描');await refreshCompanionPage();}
    finally{btn.disabled=false;}
    return;
  }
  if(d.companionDelete&&confirm('取消接入只会停止只读观测，不会删除原目录或历史 Timeline 记录。确定吗？')){
    await api('companions/'+encodeURIComponent(d.companionDelete)+'/delete',{});
    toast('已取消外部目录接入');
    await navigateTo({type:'timelines'});
    return;
  }
  if(btn.id==='companion-preview-btn'){
    const path=($('companion-add-path')?.value||'').trim();
    if(!path){toast('请先填写目录绝对路径');return;}
    btn.disabled=true;
    try{
      const res=await api('companions',{path,preview_only:true});
      const p=res.preview||{};
      const box=$('companion-add-preview');
      box.hidden=false;
      box.innerHTML=`<strong>识别成功 · ${esc(p.probe_label||'通用目录观测')}</strong>${p.probe_plugin?` <span class="tag-chip tag-chip-sm">插件: ${esc(p.probe_plugin)}</span>`:''}<br><span class="small muted">${esc(p.headline||'')}</span>`;
      if(!$('companion-add-title').value&&p.inferred_title)$('companion-add-title').value=p.inferred_title;
    }finally{btn.disabled=false;}
    return;
  }
  if(btn.id==='companion-sub-test-btn'){
    const id=$('companion-sub-id').value,route=$('companion-sub-outlet').value;
    const box=$('companion-sub-test-status');
    box.hidden=false;box.textContent='正在发送测试通知…';
    try{
      const res=await api('topics/'+encodeURIComponent(id)+'/notify-test',{route});
      box.textContent=res.delivered?'测试通知发送成功。':'发送失败：'+(res.error||'未知错误');
    }catch(e){box.textContent='发送失败：'+e.message;}
  }
}));

document.addEventListener('submit',event=>{
  if(event.target.id==='companion-add-form'){
    event.preventDefault();
    safely(async()=>{
      const err=$('companion-add-error');err.hidden=true;
      const path=$('companion-add-path').value.trim();
      const tags=$('companion-add-tags').value.split(/[,，\s]+/).map(s=>s.trim()).filter(Boolean);
      const extUrl=$('companion-add-extref').value.trim();
      const body={
        path,
        title:$('companion-add-title').value.trim(),
        owner:$('companion-add-owner').value.trim(),
        stall_minutes:Number($('companion-add-stall').value)||30,
        tags,
        ...(extUrl?{external_ref:{url:extUrl}}:{}),
        subscription:{route:$('companion-add-outlet').value||'workspace',preset:'core',highlight:false},
      };
      try{
        const res=await api('companions',body);
        $('companion-add-dialog').close();
        toast('已接入外部目录 (L0)');
        await navigateTo({type:'companion',id:res.companion.id});
      }catch(e){err.textContent=e.message;err.hidden=false;}
    });
  }else if(event.target.id==='companion-sub-form'){
    event.preventDefault();
    safely(async()=>{
      const err=$('companion-sub-error');err.hidden=true;
      const id=$('companion-sub-id').value;
      try{
        await api('topics/'+encodeURIComponent(id)+'/subscribe',{
          route:$('companion-sub-outlet').value||'workspace',
          preset:$('companion-sub-preset').value||'core',
          highlight:Boolean($('companion-sub-highlight').checked),
          stall_minutes:Number($('companion-sub-stall').value)||30,
        });
        $('companion-sub-dialog').close();
        toast('通知订阅已保存');
        if(page==='overview')refreshWorkOverview(true);
        else if(page==='companion')refreshCompanionPage();
      }catch(e){err.textContent=e.message;err.hidden=false;}
    });
  }
});
