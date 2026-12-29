'use strict';

function resourceUrl(value){
  try{
    const url=new URL(value);
    return ['http:','https:'].includes(url.protocol)?url.href:'';
  }catch{return '';}
}

function resourceSafeHash(value){
  if(typeof value!=='string')return '';
  const prefixes=['#work/','#run/','#edit/','#loop/','#resources','#loop_definitions'];
  return prefixes.some(p=>value.startsWith(p))&&!/\s/.test(value)?value:'';
}

function resourceLocation(value,kind,label){
  const url=kind==='url'&&resourceUrl(value);
  return url?`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)} ↗</a><small>${esc(value)}</small>`:
    `<code>${esc(value)}</code>`;
}

function resourcePreviewLinkHTML(item){
  const links=[];
  const hash=item.link?resourceSafeHash(item.link):'';
  const ext=item.link&&!hash?resourceUrl(item.link):'';
  const hasLink=Boolean(hash||ext);
  if(item.timeline_id){
    const href=`#work/timelines/${encodeURIComponent(item.timeline_id)}`;
    links.push(`<a class="resource-item-link" href="${esc(href)}" data-route-link>${esc(hasLink?'查看来源实验 →':(item.link_label||'查看来源实验 →'))}</a>`);
  }
  if(hash){
    links.push(`<a class="resource-item-link" href="${esc(hash)}" data-route-link>${esc(item.link_label||'查看关联页面 →')}</a>`);
  }else if(ext){
    links.push(`<a class="resource-item-link" href="${esc(ext)}" target="_blank" rel="noopener noreferrer">${esc(item.link_label||'打开原文 ↗')}</a>`);
  }
  return links.length?`<div class="resource-item-links">${links.join('')}</div>`:'';
}

function resourcePreviewHTML(preview={}){
  const facts=preview.facts?.length?`<dl class="resource-facts">${preview.facts.map(fact=>`<div><dt>${esc(fact.label)}</dt><dd>${esc(fact.value)}</dd></div>`).join('')}</dl>`:'';
  const sections=(preview.sections||[]).filter(section=>section.items.length).map(section=>`
    <section class="resource-preview-section"><h3>${esc(section.title)}</h3>
    <ul>${section.items.map(item=>`<li>
      <div class="resource-preview-item-head"><strong>${esc(item.title)}</strong>${resourcePreviewLinkHTML(item)}</div>
      <p>${esc(item.text)}</p>${item.details?`<details><summary>展开详情</summary><p>${esc(item.details)}</p></details>`:''}
    </li>`).join('')}</ul></section>`).join('');
  return preview.summary||facts||sections?`<section class="resource-panel">
    <h2>资源预览</h2>${preview.summary?`<p>${esc(preview.summary)}</p>`:''}${facts}${sections}</section>`:'';
}

function resourceUsedByHTML(usedBy=[]){
  if(!usedBy.length){
    return `<section class="resource-panel resource-usage"><h2>引用此资源的 Loop</h2><p class="small muted">尚未被任何 Loop 节点挂载。可在对话中让 Agent 用 <code>edit_loop(action="put_node", resources=[...])</code> 挂到决策或总结节点。</p></section>`;
  }
  return `<section class="resource-panel resource-usage"><h2>引用此资源的 Loop（${usedBy.length}）</h2>
    <ul class="resource-used-list">${usedBy.map(ref=>{
      const loopHref=routeHash({type:'editor',id:ref.id});
      const badge=ref.kind==='draft'
        ?`<span class="resource-kind is-draft">草稿 rev ${esc(ref.revision??'')}</span>`
        :`<span class="resource-kind">v${esc(ref.version||'')}</span>`;
      const nodes=(ref.nodes||[]).map(n=>`<a class="tag-chip tag-chip-sm" href="${esc(routeHash({type:'editor',id:ref.id,node:n.id}))}" data-route-link>${esc(n.label||n.id)}</a>`).join('');
      return `<li><div class="resource-used-head">${badge}<a class="resource-used-loop" href="${esc(loopHref)}" data-route-link>${esc(ref.name||ref.loop_id)}</a></div><div class="tag-list">${nodes}</div></li>`;
    }).join('')}</ul></section>`;
}

async function openSharedResources(route,serial){
  const root=$('resources-content');
  const nextResId=route.id||'';
  const sameScope=(root?.dataset?.resourceId??'')===nextResId;
  const hasContent=typeof hasRenderedContent==='function'?hasRenderedContent(root):Boolean(root?.innerHTML?.trim());
  let loadToken=0;
  if(sameScope&&hasContent&&typeof beginLoading==='function')loadToken=beginLoading(root);
  else if(sameScope&&hasContent&&typeof setLoadingState==='function')setLoadingState(root,true);
  else root.innerHTML='<p class="muted">正在读取资源…</p>';
  try{
    const result=await api(route.id?'resources/'+encodeURIComponent(route.id):'resources');
    if(serial!==navigationSerial)return;
    if(root?.dataset)root.dataset.resourceId=nextResId;
    if(!route.id){
      const usage=result.usage||{};
      root.innerHTML=result.resources.length?`<ul class="resource-list">${result.resources.map(item=>{
        const count=usage[item.id]||0;
        const countPill=count?`<span class="resource-usage-pill">被 ${count} 个 Loop 引用</span>`:'';
        const updated=item.updated_at?`<small class="muted resource-updated">${esc(runDate(item.updated_at))}</small>`:'';
        return `<li><div class="resource-list-head"><span class="resource-kind">${item.location_kind==='url'?'链接':'目录'}</span>
        <h2>${navLink({type:'resources',id:item.id},item.name)}</h2>${countPill}${updated}</div>
        ${item.description?`<p>${esc(item.description)}</p>`:''}</li>`;
      }).join('')}</ul>`:
        '<div class="resource-panel"><p class="muted">目录中还没有共享资源或经验库。可以在对话中让 Agent 调用 <code>resources(action="set", ...)</code> 挂载你已有的经验库目录/链接与对应 Skill。</p></div>';
      return;
    }
    const item=result.resource;
    const updated=item.updated_at?` · 更新于 ${runDate(item.updated_at)}`:'';
    root.innerHTML=`<article class="resource-detail">
      <div class="resource-title">
        <a class="back-link" href="#resources" data-route-link>← 全部共享资源</a>
        <h2 id="shared-resource-title">${esc(item.name)}</h2>
        <small class="muted"><code>${esc(item.id)}</code> · rev ${esc(item.revision)}${esc(updated)}</small>
        ${item.description?`<p>${esc(item.description)}</p>`:''}
      </div>
      ${resourcePreviewHTML(item.preview)}
      ${resourceUsedByHTML(result.used_by)}
      <section class="resource-panel resource-access"><h2>访问与节点引用</h2><dl>
        <div><dt>资源位置</dt><dd>${resourceLocation(item.location,item.location_kind,'打开资源')}</dd></div>
        <div><dt>Skill 入口</dt><dd>${resourceLocation(item.skill,item.skill_kind,'打开 Skill')}</dd></div>
        <div><dt>资源 ID</dt><dd><code>${esc(item.id)}</code> <button type="button" id="resource-copy">复制 ID</button></dd></div>
      </dl></section></article>`;
    const copyBtn=$('resource-copy');
    copyBtn.addEventListener('click',()=>safely(()=>copyWithFeedback(copyBtn,item.id,'已复制资源 ID')));
  }catch(error){
    if(serial!==navigationSerial)return;
    if(root?.dataset)root.dataset.resourceId='';
    root.innerHTML=`<p class="resource-panel" role="status">${esc(error.message)}</p>`;
  }finally{
    if(loadToken){
      if(typeof endLoading==='function')endLoading(root,loadToken);
      else if(serial===navigationSerial&&typeof setLoadingState==='function')setLoadingState(root,false);
    }
  }
}
