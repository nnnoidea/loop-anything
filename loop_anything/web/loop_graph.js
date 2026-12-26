'use strict';
// Definition relationships, not runtime Task dependencies or inferred business routes.
function loop_definitionEdges(bp){
  return Object.entries(bp.plans || {}).flatMap(([name,plan])=>Object.entries(plan.steps).flatMap(([key,step])=>[
    ...(step.after || []).filter(k=>plan.steps[k]).map(k=>({id:name,from:plan.steps[k].node,to:step.node})),
    ...Object.entries(step.inputs || {}).flatMap(([port,source])=>{
      if(source.from && plan.steps[source.from])return [{id:name,from:plan.steps[source.from].node,to:step.node,output:source.port,input:port}];
      const seedPort=Object.entries(bp.seed?.outputs || {}).find(([,d])=>d.id===source.record)?.[0];
      return seedPort?[{id:name,from:bp.entry,to:step.node,output:seedPort,input:port}]:[];
    })
  ]));
}
function loopRelationships(bp,fallback=bp.fallback_node){
  const edges=[];
  function add(from,to,kind,detail){
    if(!Object.hasOwn(bp.nodes,from)||!Object.hasOwn(bp.nodes,to)||(from==='$flow_agent'&&bp.nodes[from].builtin==='flow_agent')||(to==='$flow_agent'&&bp.nodes[to].builtin==='flow_agent'))return;
    let edge=edges.find(e=>e.from===from&&e.to===to&&e.kind===kind);
    if(!edge){edge={from,to,kind,details:[]};edges.push(edge);}
    if(!edge.details.includes(detail))edge.details.push(detail);
  }
  for(const e of loop_definitionEdges(bp))add(e.from,e.to,'dependency',e.output?`${e.id} · ${e.output} → ${e.input}`:`${e.id || '规则'} · 先后依赖`);
  for(const [id,n] of Object.entries(bp.nodes))for(const target of n.plan_nodes || [])add(id,target,'planning','作者声明可安排；实际是否创建由执行时决定');
  for(const [id,n] of Object.entries(bp.nodes))for(const route of n.routes||[])for(const step of Object.values(bp.plans?.[route.plan]?.steps||{}))add(id,step.node,'routing',`${route.id} · ${route.event} → ${route.plan}${route.when?' · 满足条件时':''}${route.each?' · 按 '+route.each+' 逐项触发':''}`);
  const reaches=(from,to,skip,seen=new Set())=>from===to||(!seen.has(from)&&(seen.add(from),edges.some(e=>e!==skip&&e.from===from&&reaches(e.to,to,skip,seen))));
  for(const e of edges)e.repeats=['planning','routing'].includes(e.kind)&&reaches(e.to,e.from,e);
  if(typeof fallback==='string'&&Object.hasOwn(bp.nodes,fallback))for(const id of Object.keys(bp.nodes))if(id!==fallback)add(id,fallback,'recovery','失败或未覆盖情况仍未解决时，按操作权与运行限制进入已配置兜底；正常等待不触发');
  return edges;
}
function overviewNodeMessage(event,iframe,nodes){
  const data=event.data;
  return iframe&&event.source===iframe.contentWindow&&data?.type==='loop-node-select'&&typeof data.node==='string'&&Object.hasOwn(nodes,data.node)?data.node:null;
}
function overviewHeightMessage(event,iframe){
  const data=event.data;
  if(!iframe||event.source!==iframe.contentWindow||data?.type!=='loop-overview-height')return null;
  if(!Number.isSafeInteger(data.height)||data.height<=0)return null;
  return Math.min(data.height,100000);
}
function readerNodeListHTML(definition={},notice='',implementations={}){
  const nodesMap=definition.nodes||{};
  const allIds=Object.keys(nodesMap);
  const head=notice&&(allIds.length||notice.includes('无法读取'))?`<p class="reader-flow-notice muted">${esc(notice)}</p>`:'';
  if(!allIds.length)return head+'<p class="reader-no-nodes muted">这个 Loop 还没有节点。</p>';

  // Build topological order from entry along declared routes & plan edges
  const rels=loopRelationships(definition);
  const adj=new Map(allIds.map(id=>[id,[]]));
  for(const e of rels){
    if(adj.has(e.from)&&e.from!==e.to)adj.get(e.from).push(e);
  }
  const ordered=[],seen=new Set();
  const queue=definition.entry&&nodesMap[definition.entry]?[definition.entry]:[];
  while(queue.length){
    const cur=queue.shift();
    if(seen.has(cur))continue;
    seen.add(cur);ordered.push(cur);
    for(const e of (adj.get(cur)||[]))if(!seen.has(e.to))queue.push(e.to);
  }
  for(const id of allIds)if(!seen.has(id))ordered.push(id);

  const hasFlowAgent=allIds.some(id=>(nodesMap[id].routes||[]).some(r=>r.flow_agent===true));
  const cards=ordered.map((id,idx)=>{
    const node=nodesMap[id];
    const opts=typeof implementationOptions==='function'?implementationOptions(implementations?.[id]):{};
    const defKey=typeof defaultImplementation==='function'?defaultImplementation(implementations?.[id]):Object.keys(opts)[0];
    const cfg=opts[defKey];
    const kind=cfg?.kind||'';
    const kindLbl=({agent:'Agent',command:'脚本',external:'外部作业',timer:'计时',event:'事件',approval:'审批',loop:'子 Loop'})[kind]||kind;
    const routes=node.routes||[];
    const ruleRoutes=routes.filter(r=>r.plan);
    const agentRoutes=routes.filter(r=>r.flow_agent);
    const nextId=ordered[idx+1];
    const edgeToNext=nextId?rels.find(e=>e.from===id&&e.to===nextId):null;
    const card=`<button type="button" class="live-node-card ${id===definition.entry?'is-completed':''}" data-editor-node="${esc(id)}">
      <div class="live-node-top">
        <span class="live-node-dot"></span>
        <span>${esc(kindLbl||'节点')}</span>
        ${id===definition.entry?'<span class="live-node-count">入口</span>':''}
      </div>
      <strong class="live-node-name">${esc(node.label||id)}</strong>
      <div class="live-node-foot">
        ${ruleRoutes.length?`<span class="live-node-metric">规则 ${ruleRoutes.length}</span>`:''}
        ${agentRoutes.length?`<span class="live-node-metric">决策 ${agentRoutes.length}</span>`:''}
        ${node.resources?.length?`<span class="live-node-metric">资源 ${node.resources.length}</span>`:''}
      </div>
    </button>`;
    const arrow=nextId?`<div class="live-flow-arrow is-fired ${edgeToNext?'is-rule':''}">
      <span class="live-arrow-tag">${esc(edgeToNext?(edgeToNext.kind==='routing'?'确定性路由':'依赖'):'下一步')}</span>
      <span class="live-arrow-line">→</span>
    </div>`:'';
    return card+arrow;
  });
  if(hasFlowAgent){
    cards.push(`<div class="live-flow-arrow is-fired is-agent"><span class="live-arrow-tag">按需唤醒</span><span class="live-arrow-line">⇢</span></div>
      <div class="live-node-card is-flow-agent" style="cursor:default">
        <div class="live-node-top"><span class="live-node-dot"></span><span>内置路由决策</span></div>
        <strong class="live-node-name">流程决策 ($flow_agent)</strong>
        <div class="live-node-foot"><span class="live-node-metric">按需触发</span></div>
      </div>`);
  }
  return head+`<div style="padding:12px 20px 16px"><div class="live-flow-strip">${cards.join('')}</div></div>`;
}
// Agent-authored explanatory page; execution still comes from the Loop definition.
function overviewFlowHTML(item){
  const asset=(item.assets||[]).find(a=>a.path==='docs/flow.html');
  if(!asset)return readerNodeListHTML(item.loop_definition,'已根据 Loop 状态机定义自动生成节点拓扑图（点击任意节点查看契约、Skill 与状态转移）。',item.implementations||{});
  try{
    const html=new TextDecoder('utf-8',{fatal:true}).decode(Uint8Array.from(atob(asset.base64),c=>c.charCodeAt(0)));
    // Opaque-origin sandbox: an imported page cannot access platform cookies, DOM or APIs.
    const bridgeURL=location.origin+'/flow_bridge.js';
    // CSP host sources cannot express an IPv6 address. Authorize only the bridge element.
    const nonce=randomKey();
    const policy=`<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'">`;
    // Keep overview sections stacked when opening the inspector changes the iframe width.
    const style=`<style>
      html,body{height:auto!important;min-height:0!important;overscroll-behavior-y:auto!important}
      body{margin:0!important;padding:16px!important}
      .am-toolbar,.am-reply-bar,.am-comment-toggle,.am-colophon{display:none!important}
      .am-sheet,.am-doc{padding:0!important}
      .am-grid{grid-template-columns:minmax(0,1fr)!important}
      .am-grid>.am-panel{grid-column:1/-1!important}
      .am-head{padding-inline-end:0!important}
      [data-loop-node][role=button]{cursor:pointer}
      [data-loop-node][role=button]:focus-visible{outline:3px solid #446aff;outline-offset:4px}
      [data-loop-node][aria-pressed=true]{filter:drop-shadow(0 0 4px #446aff)}
      [data-loop-node][aria-pressed=true]>:is(rect,path,polygon,ellipse){stroke:#446aff;stroke-width:3px}
    </style>`;
    const nodes=JSON.stringify(Object.entries(item.loop_definition?.nodes||{}).map(([id,n])=>[id,n.label||id]));
    const bridge=`<script nonce="${nonce}" src="${esc(bridgeURL)}" data-nodes="${esc(nodes)}" defer></script>`;
    // The host's script-src 'self' is inherited by srcdoc. Use a trusted external bridge,
    // and one viewer policy instead of the exported page's inline-script hash policy.
    const pageHTML=html.replace(/<!doctype[^>]*>/i,'').replace(/<meta\b(?:[^"'<>]|"[^"]*"|'[^']*')*>/gi,tag=>/\bhttp-equiv\s*=\s*(?:"content-security-policy"|'content-security-policy'|content-security-policy(?=[\s/>]))/i.test(tag)?'':tag);
    return `<iframe class="authored-flow" title="Loop 整体流程图" height="600" sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc="${esc('<!doctype html>'+policy+style+bridge+pageHTML)}"></iframe>`;
  }catch(error){return readerNodeListHTML(item.loop_definition,'整体流程图无法读取，可点击下方节点查看详情。',item.implementations||{});}
}

function effectiveFallback(item,override){
  if(override!==undefined)return override;
  return item.settings&&Object.hasOwn(item.settings,'fallback_node')?item.settings.fallback_node:item.loop_definition.fallback_node;
}
function relationshipText(edge){
  if(edge.kind==='recovery')return ['异常仍未解决','兜底任务待执行','需启用兜底、实现就绪，并等待同一任务的旧执行安全结束'];
  if(edge.kind==='routing')return ['声明的事件被接受且触发条件成立','平台填入参数 → 生成模板任务','结果写入与任务生成一并提交；同一报告不会重复生成'];
  if(edge.kind==='planning')return ['按授权安排后续工作','新增任务 → 等待输入','表示可以安排，不会仅因上游完成而自动创建'];
  return ['前置完成 / 所需结果已提交','已有下游任务 → 输入齐备后就绪','下游必须已安排，且全部输入、暂停点及执行条件满足'];
}
function waitSummary(config){
  if(!config)return '';
  const value=v=>v&&typeof v==='object'?(Object.hasOwn(v,'$')?'引用 '+(Array.isArray(v.$)?v.$.join('.'):v.$):pretty(v)):String(v??'');
  if(config.kind==='timer')return config.wait?.until!==undefined?'◷ 等到 '+value(config.wait.until):'◷ 等待 '+value(config.wait?.seconds??'?')+' 秒';
  if(config.kind==='event')return '◇ 等待事件 '+(config.event||'待设置')+(config.wait?.key?' · '+value(config.wait.key):' · 按任务关联标识')+(config.wait?.timeout!==undefined?' · '+value(config.wait.timeout)+' 秒超时':'');
  if(config.kind==='approval')return '等待用户确认';
  return '';
}
function nodeNotices(item,id,config){
  const authored=(lifecycleOf(config)?.transitions||[]).flatMap(rule=>(rule.notify||[]).map(notice=>({stage:lifecycleName(rule.from)+' → '+lifecycleName(rule.to),event:lifecycleEventName(config,rule.event),when:rule.when,...notice})));
  const hooks=(item.settings?.hooks||[]).filter(h=>h.enabled!==false&&h.action==='notify'&&(h.target.node===id||item.tasks?.[h.target.tasks]?.spec.node===id)).map(h=>({stage:({before:'派发前',after:'完成后',transition:'状态转移时'})[h.phase],event:[h.event&& (lifecycleEvents[h.event]||h.event),h.to&&('进入 '+lifecycleName(h.to)),h.target.tasks&&('任务 '+h.target.tasks)].filter(Boolean).join(' · '),message:h.message||'任务通知',route:h.route||'default'}));
  return authored.concat(hooks);
}
function nodeSignalsHTML(item,id,config){
  const wait=waitSummary(config),notices=nodeNotices(item,id,config),conditional=Object.entries(item.loop_definition.plans||{}).flatMap(([plan,p])=>Object.entries(p.steps).filter(([,s])=>s.node===id&&s.when).map(([step])=>plan+' / '+step));
  return nodeAxesHTML(item,id,config)+`<div class="node-signals">${item.loop_definition.nodes[id].routes?.length?`<span class="node-routes">事件触发 · ${item.loop_definition.nodes[id].routes.length} 条规则</span>`:''}${conditional.length?`<span class="node-conditional" title="${esc(conditional.join('；'))}">◇ 含条件安排 · ${conditional.length} 个模板步骤</span>`:''}${wait?`<span class="node-wait" title="${esc(wait)}">${esc(wait)}</span>`:''}${notices.length?`<span class="node-notifies" title="${esc(notices.map(n=>n.stage+' · '+n.event).join('；'))}">◇ ${esc([...new Set(notices.map(n=>n.event||n.stage))].join(' / '))}通知 · ${notices.length}</span>`:''}</div>`;
}
function nodeExecutorText(config){
  const kind=config?.kind;
  const who=({agent:'Agent',command:'脚本',external:'脚本提交 → 外部执行 → 脚本检查',timer:'平台计时',event:'平台等待外部事件',approval:'用户确认',loop:'平台调用子 Loop',mock:'平台模拟'})[kind]||'未选用实现';
  const executor=config?.dispatch?.agent_id||config?.dispatch?.capability||[config?.agent_cli,config?.executor].filter(Boolean).join(' · ');
  return who+(executor?' · '+executor:'');
}
function nodeAxesHTML(item,id,config,status=undefined){
  const node=item.loop_definition.nodes[id],routes=node.routes||[],agent=routes.some(r=>r.flow_agent===true);
  const rules=routes.some(r=>r.plan)||loop_definitionEdges(item.loop_definition).some(e=>e.from===id);
  const mode=agent?(rules?'mixed':'agent'):(rules?'rules':node.plan_nodes?.length?'task':'none');
  const kind=config?.kind||'unknown',symbol=({agent:'✦',command:'⌘',external:'↗',event:'◇',timer:'◷',approval:'?',loop:'↳'})[kind]||'?';
  const who=nodeExecutorText(config);
  const advancement=({mixed:'平台规则 / 流程 Agent',agent:'流程 Agent',rules:'平台按规则',task:'执行者安排后续任务',none:'未声明后续'})[mode];
  const details=routes.map(r=>`${r.event}${hasTransitionCondition(r)?'（有条件）':''} → ${r.flow_agent?'流程 Agent':r.plan}`).join('；');
  const state=status===undefined?(item.tasks?'按具体 Task 查看':'未运行'):status;
  return `<span class="node-axes"><span class="node-axis"><span class="executor-shape executor-${esc(kind)}" aria-hidden="true">${symbol}</span><span>运行：${esc(who)}</span></span><span class="node-axis advancement advancement-${mode}" title="${esc(details||advancement)}">推进：${esc(advancement)}</span>${state!==null?`<span class="node-axis axis-state">状态：${esc(state)}</span>`:''}</span>`;
}
function flowRoutesHTML(bp,id,config){
  const routes=(bp.nodes[id].routes||[]).filter(r=>r.flow_agent);
  return routes.length?`<section class="flow-route-details"><h4>内置流程 Agent · ${routes.length} 个决策点</h4>${routes.map(r=>`<article class="flow-route-role"><strong>${esc(r.event)} → 流程 Agent</strong>${transitionRolesHTML(executionRole(config),{kind:'agent',label:'流程 Agent'},{kind:'unknown',label:'由 Agent 选择'},['来源执行','后续判断','目标执行'])}<p class="small muted">入口由状态机匹配事件与条件；触发后由流程 Agent 决定后续安排。</p>${hasTransitionCondition(r)?`<div class="flow-route-condition">触发条件：${transitionConditionHTML(r)}</div>`:''}<details><summary>完整规则 · ${esc(r.id)}</summary><pre>${esc(pretty(r))}</pre></details></article>`).join('')}<p class="small muted">读取 Loop 说明与事件证据，决定后续安排；实际选择、结果和会话保存在来源任务下。</p></section>`:'';
}
function noticeScheduleHTML(item,bindings={}){
  const rows=Object.entries(item.loop_definition.nodes).flatMap(([id,n])=>nodeNotices(item,id,chosenImplementation(item,id,bindings)).map(notice=>({...notice,node:n.label||id})));
  return `<details class="notice-schedule" open><summary>通知发生在什么时候 · ${rows.length} 项安排</summary><p class="small muted">按当前选用的实现展示；切换实现会采用对应规则。脚本或 Agent 临时发送的通知见运行记录。</p>${rows.length?`<div class="matrix-scroll"><table><thead><tr><th>节点 / 阶段</th><th>通知 / 询问</th><th>出口</th></tr></thead><tbody>${rows.map(n=>`<tr><td><strong>${esc(n.node)}</strong><small>${esc(n.stage)} · ${esc(n.event)}${n.when?' · 满足条件时':''}</small>${n.when?`<details><summary>条件</summary><pre>${esc(pretty(n.when))}</pre></details>`:''}</td><td>${esc(n.message)}${n.reply?'<small>需要回复；是否等待由等待任务决定</small>':''}</td><td>${esc(n.route==='workspace'?'平台通知区':!n.route||n.route==='default'?'本次 Run 的通知出口':n.route)}</td></tr>`).join('')}</tbody></table></div>`:'<p class="small muted">当前实现没有声明阶段通知。</p>'}<p class="small">平台还会在 Run 完成、Agent 连续失败三次并暂停时通知。实际发送目标由本次 Run 选择。</p></details>`;
}
function nodeInputRows(bp,id){
  const node=bp.nodes[id],contexts=id===bp.entry?[{step:bp.seed,plan:null,key:null}]:Object.entries(bp.plans||{}).flatMap(([plan,p])=>Object.entries(p.steps||{}).filter(([,s])=>s.node===id).map(([key,step])=>({plan,key,step})));
  return contexts.flatMap(c=>Object.keys(node.inputs||{}).map(port=>{
    const source=c.step?.inputs?.[port],keys=source&&typeof source==='object'?Object.keys(source).filter(k=>['from','record','records','run','settings','literal','$','task_ref','task_refs'].includes(k)):[];
    let missing=keys.length!==1,text=missing?'尚未指定来源':sourceText(source);
    if(source&&Object.hasOwn(source,'from')){const upstream=bp.plans[c.plan]?.steps?.[source.from],n=bp.nodes[upstream?.node];missing=!n||!Object.hasOwn(n.outputs||{},source.port);text=missing?'上游步骤或输出已不存在':`${n.label||upstream.node} / ${source.port}${source.collect?'（汇总）':''}`;}
    return {...c,port,missing,text};
  }));
}
function nodeInputsHTML(bp,id,editable=false){
  const rows=nodeInputRows(bp,id);if(!Object.keys(bp.nodes[id].inputs||{}).length)return '';
  return `<section class="node-input-sources"><h4>输入从哪里来</h4>${rows.length?rows.map(row=>`<div class="input-source ${row.missing?'input-gap':''}"><strong>${esc(row.port)}</strong><span>${esc(row.text)}</span><small>${esc(row.plan?row.plan+' / '+row.key:'入口输入')}</small></div>`).join(''):'<p class="small muted">尚未加入构建模板；创建具体任务时需提供这些输入。</p>'}</section>`;
}
// The selected flow node is the single source of inspector context. Candidate browsing is read-only.
function nodeStateInspectorHTML(item,id,candidate){
  const options=implementationOptions(item.implementations[id]);
  const selected=candidate??defaultImplementation(item.implementations[id])??Object.keys(options)[0];
  const config=options[selected],node=item.loop_definition.nodes[id];
  const refs=[...new Set([...(config?.command||[]),...(config?.observe||[])].map(x=>x.replace(/^\.\//,'')))].filter(path=>(item.assets||[]).some(a=>a.path===path));
  return `<section class="state-task-context"><strong>“${esc(node.label||id)}”任务的执行规则</strong><details><summary>任务说明与事件来源</summary><p class="small muted">${item.tasks?'这里展示节点规则，具体 Task 的参数与执行记录在运行列表中查看。':'定义视图：描述该节点生成的任务，尚不是某次实际执行。'}</p><p>${esc(node.instructions||(node.skills||[]).map(s=>s.name||s.path).join('、'))}</p><p class="small muted">自定义事件由业务实现判断并报告；“附加条件”是平台收到事件后再检查的条件。具体阈值以脚本、Skill 及它们引用的实现为准。</p>${refs.map(path=>`<button type="button" data-open-scheme-asset="${esc(path)}">查看 ${esc(path)}</button>`).join('')}</details></section>${config?`<p class="state-implementation-caption">规则对应方案：<strong>${esc(config.label||selected)}</strong>${selected===defaultImplementation(item.implementations[id])?' · 默认方案':''}</p>`:''}${config?nodeSignalsHTML(item,id,config):''}${nodeStateHTML(item,id,config,false)}`;
}
function relationshipRolesHTML(item,edge,selectedId,config){
  const implementation=id=>id===selectedId?config:chosenImplementation(item,id,item.settings?.bindings||{});
  const source=executionRole(implementation(edge.from)),target=executionRole(implementation(edge.to));
  const decision=edge.kind==='planning'?{...source,label:source.kind==='agent'?'Agent 显式安排':source.kind==='script'||source.kind==='external'?'脚本显式安排':'执行者显式安排'}:{kind:'machine',label:'状态机'};
  return transitionRolesHTML(source,decision,target,['来源执行','推进判断',edge.to===selectedId?'目标执行':'目标执行（默认）']);
}
function nodeStateHTML(item,id,config,matrixOpen=true){
  const bp=item.loop_definition,fallback=effectiveFallback(item),edges=loopRelationships(bp,fallback);
  const context={taskLabel:bp.nodes[id]?.label||id,fallback:fallback?(bp.nodes[fallback]?.label||fallback):null,fallbackNode:bp.nodes[fallback]?fallback:null};
  const label=n=>bp.nodes[n]?.label||n;
  const cards=rows=>rows.map(e=>{const [from,to,condition]=relationshipText(e),tone=e.kind==='recovery'?'failure':e.kind==='planning'?'other':'normal';return `<article class="state-relation tone-${tone}"><span class="transition-tag tone-${tone}">${{dependency:'依赖就绪',routing:'事件创建任务',planning:'可安排任务',recovery:'异常兜底'}[e.kind]}</span><strong>${esc(label(e.from))} → ${esc(label(e.to))}</strong>${relationshipRolesHTML(item,e,id,config)}<p>${esc(from)} → ${esc(to)}</p>${e.from===e.to?`<p>${['planning','routing'].includes(e.kind)?'再次安排同一节点，创建新 Task。':'同一节点的不同 Task 之间的依赖。'}这不是当前 Task 的重试。</p>`:''}<small>${esc(condition)}</small><details><summary>关系依据</summary><p>${esc(e.details.join('；'))}</p></details></article>`;}).join('');
  const incoming=edges.filter(e=>e.to===id&&e.from!==id),outgoing=edges.filter(e=>e.from===id);
  const section=(direction,title,rows,empty,extra='')=>`<section class="state-direction" data-state-panel="${direction}" hidden><h4>${title}<span>${rows.length} 条关系</span></h4>${cards(rows)||`<p class="small muted">${empty}</p>`}${extra}</section>`;
  return `<div class="node-state-view"><div class="state-direction-tabs" role="group" aria-label="转移方向"><button type="button" data-state-direction="internal" aria-pressed="true">执行状态</button><button type="button" data-state-direction="outgoing" aria-pressed="false">↗ 转出关系 · ${outgoing.length}</button><button type="button" data-state-direction="incoming" aria-pressed="false">↙ 转入关系 · ${incoming.length}</button></div><section class="state-internal" data-state-panel="internal"><h3>执行状态</h3>${config?lifecycleMatrix(config,undefined,matrixOpen,context):'<p class="muted">该节点尚未配置实现。</p>'}</section>${section('outgoing','↗ 从本节点转出',outgoing,'未声明到固定业务节点的关系。')}${flowRoutesHTML(bp,id,config)}${section('incoming','↙ 转入本节点',incoming,'未声明其他节点到此处的关系。',nodeInputsHTML(bp,id))}<p class="small muted" data-state-panel="relations-note" hidden>转入／转出为定义中声明的任务关系：依赖推进已有任务，事件或显式安排可创建新任务；不是一次执行内的状态跳转。运行中由 Agent / 脚本临时安排的关系不在此推断。</p></div>`;
}
document.addEventListener('click',event=>{
  const button=event.target.closest('[data-state-direction]');if(!button)return;
  const root=button.closest('.node-state-view'),direction=button.dataset.stateDirection;
  root.querySelectorAll('[data-state-direction]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));
  root.querySelectorAll('[data-state-panel]').forEach(p=>p.hidden=p.dataset.statePanel==='relations-note'?direction==='internal':p.dataset.statePanel!==direction);
});
