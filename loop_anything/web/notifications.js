'use strict';
let notificationChannels={revision:0,channels:{},outlets:[],owner_defaults:{}};

function channelConfigMap(src=notificationChannels){
  if(src?.channel_configs&&typeof src.channel_configs==='object'&&!Array.isArray(src.channel_configs))return src.channel_configs;
  if(src?.channels&&typeof src.channels==='object'&&!Array.isArray(src.channels))return src.channels;
  return {};
}

function unifiedNotificationOutlets(src=notificationChannels){
  const list=[];const seen=new Set();
  const push=item=>{
    const id=String(item?.route||item?.id||'').trim();
    if(!id||seen.has(id))return;
    seen.add(id);
    list.push({
      id,
      label:String(item.label||id),
      kind:item.kind||(item.webhook_url?'webhook':'command'),
      destination:String(item.destination||item.webhook_url||''),
      is_group:Boolean(item.is_group),
      owner:String(item.owner||''),
    });
  };
  if(Array.isArray(src?.outlets)){
    for(const o of src.outlets)push(o);
    return list;
  }
  push({id:'workspace',label:'仅平台站内记录',kind:'workspace'});
  for(const [id,c] of Object.entries(channelConfigMap(src))){
    push({id,label:c?.label||id,kind:c?.webhook_url?'webhook':'command',destination:c?.destination||c?.webhook_url||'',is_group:Boolean(c?.is_group),owner:c?.owner||''});
  }
  return list;
}

function runNotificationRoute(r){return r.settings.notification_route||(r.settings.has_notification_command||r.settings.notification_command?.length?'user':'workspace');}

function outletOptions(selected='default',withDefault=true,portable=false){
  const unified=portable?[]:unifiedNotificationOutlets(notificationChannels);
  const values={
    ...(withDefault?{default:'本次运行默认出口'}:{}),
    workspace:'仅平台站内记录',
    ...(!portable?{user:'沿用本次发送命令'}:{}),
    ...Object.fromEntries(unified.filter(o=>o.id!=='workspace').map(o=>[o.id,o.label])),
  };
  if(selected&&!Object.hasOwn(values,selected))values[selected]=selected+'（尚未配置）';
  return Object.entries(values).map(([id,label])=>`<option value="${esc(id)}" ${id===selected?'selected':''}>${esc(label)}</option>`).join('');
}

let notificationChannelsLoaded=false,notificationChannelsPromise=null;
async function loadNotificationChannels(){
  const promise=api('notification-channels').then(data=>{
    notificationChannels=data;
    notificationChannelsLoaded=true;
    document.querySelectorAll('[data-outlet-select]').forEach(el=>el.innerHTML=outletOptions(el.value||'workspace',el.dataset.outletSelect!=='run'));
    return notificationChannels;
  });
  notificationChannelsPromise=promise;
  try{return await promise;}
  finally{if(notificationChannelsPromise===promise)notificationChannelsPromise=null;}
}
async function ensureNotificationChannelsLoaded(){
  if(notificationChannelsLoaded)return notificationChannels;
  if(notificationChannelsPromise)return notificationChannelsPromise;
  return loadNotificationChannels();
}

const outletDialog=document.createElement('dialog');
outletDialog.id='outlet-dialog';
outletDialog.innerHTML=`<div class="dialog-heading"><h2>管理通用通知出口</h2><button class="close-dialog" aria-label="关闭">×</button></div>
<p class="small muted">配置 Webhook URL 或自定义通知命令（例如 <code>contrib/transports/slack.py</code>、<code>contrib/transports/feishu.py</code>）。平台统一推送 5 类事件：<code>fault</code> / <code>stall</code> / <code>waiting_user</code> / <code>completed</code> / <code>highlight</code>。</p>
<div id="outlet-list"></div>
<div style="display:flex;gap:8px;margin-top:12px"><button type="button" id="add-outlet">＋ 添加通知出口</button><button type="button" class="primary" id="save-outlets">保存全部出口</button></div>`;
document.body.append(outletDialog);

function outletRow(id='',c={}){
  const isCmd=Boolean(c.command&&!c.webhook_url);
  return `<section class="outlet-row">
    <div class="candidate-identity">
      <label>出口 ID<input data-outlet-id value="${esc(id)}" placeholder="team-alerts"></label>
      <label>显示名称<input data-outlet-label value="${esc(c.label||'')}" placeholder="团队告警群 / 个人私聊"></label>
    </div>
    <div class="candidate-identity">
      <label>传输方式<select data-outlet-mode><option value="webhook" ${!isCmd?'selected':''}>通用 JSON Webhook (HTTP POST)</option><option value="command" ${isCmd?'selected':''}>外部命令适配器 (stdin JSON)</option></select></label>
      <label>负责人默认归属（可选）<input data-outlet-owner value="${esc(c.owner||'')}" placeholder="填后该负责人的课题默认选此出口"></label>
    </div>
    <label data-webhook-field ${isCmd?'hidden':''}>Webhook URL<input data-outlet-webhook type="url" value="${esc(c.webhook_url||'')}" placeholder="https://hooks.example.com/services/..."></label>
    <label data-command-field ${isCmd?'':'hidden'}>适配器命令（每行一个参数，或 JSON 数组）<textarea data-outlet-command rows="3">${esc(argvText(c.command||[]))}</textarea></label>
    <div class="candidate-identity">
      <label style="display:flex;gap:6px;align-items:center"><input type="checkbox" data-outlet-group ${c.is_group?'checked':''}> <span>团队群出口（默认只推重大异常止损）</span></label>
      <label>超时秒数<input data-outlet-timeout type="number" min="1" value="${esc(c.timeout||15)}"></label>
    </div>
    <button type="button" data-remove-outlet>移除此出口</button>
  </section>`;
}

document.addEventListener('change',e=>{
  if(e.target.matches('[data-outlet-mode]')){
    const row=e.target.closest('.outlet-row'),isCmd=e.target.value==='command';
    row.querySelector('[data-webhook-field]').hidden=isCmd;
    row.querySelector('[data-command-field]').hidden=!isCmd;
  }
});

document.addEventListener('click',e=>safely(async()=>{
  const el=e.target.closest('button');if(!el)return;
  if(el.id==='notification-outlets'){
    await loadNotificationChannels();
    const entries=Object.entries(channelConfigMap(notificationChannels));
    $('outlet-list').innerHTML=entries.length?entries.map(([id,c])=>outletRow(id,c)).join(''):outletRow();
    outletDialog.showModal();
  }
  if(el.id==='add-outlet')$('outlet-list').insertAdjacentHTML('beforeend',outletRow());
  if(el.hasAttribute('data-remove-outlet'))el.closest('.outlet-row').remove();
  if(el.id==='save-outlets'){
    await withButtonBusy(el,async()=>{
      const channels={};
      for(const row of $('outlet-list').children){
        const get=k=>row.querySelector('[data-outlet-'+k+']').value;
        const id=get('id').trim();
        if(!id||Object.hasOwn(channels,id))throw new Error('出口 ID 不能为空或重复');
        const mode=get('mode');
        const base={
          label:get('label').trim()||id,
          channel:mode,
          owner:get('owner').trim(),
          is_group:Boolean(row.querySelector('[data-outlet-group]').checked),
          timeout:Number(get('timeout'))||15,
        };
        if(mode==='webhook'){
          const url=get('webhook').trim();
          if(!url.startsWith('http://')&&!url.startsWith('https://'))throw new Error(`出口 ${id} 需要有效的 http(s) Webhook URL`);
          base.webhook_url=url;
          base.destination=url;
        }else{
          base.command=readArgv(get('command'));
        }
        channels[id]=base;
      }
      await platformCall('notifications_config',{action:'set_channels',revision:notificationChannels.revision,channels});
      await loadNotificationChannels();
      outletDialog.close();
      if(page==='settings'&&activeRoute.tab==='notifications')await renderSettings('notifications');
      toast('通知出口已保存');
    });
  }
}));

const noticeDialog=document.createElement('dialog');noticeDialog.id='notice-dialog';document.body.append(noticeDialog);

function notificationCards(){
  return run.notifications.map(n=>{const nt=n.tasks&&run.tasks[n.tasks];return `<article class="notification-card"><div class="task-detail-heading"><strong>${esc(n.message)}</strong>${badge(n.status)}</div><p class="small muted">${esc(n.sender?.label||(n.route==='workspace'?'仅平台站内记录':n.route))} · ${esc(taskTime(n.at))}${n.tasks?' · '+esc(nt?taskLabel(nt):n.tasks):''}</p>${n.reply?`<p class="small">需要回复 · ${run.events.some(e=>e.name===n.reply.event&&e.key===n.reply.key)?'已收到回复':'等待回复'}</p><button data-answer-notification="${esc(n.id)}" ${['completed','terminated'].includes(run.status)?'disabled':''}>回复此询问</button>`:''}${['fault','waiting_configuration'].includes(n.status)?`<button data-retry-notification="${esc(n.id)}">${n.status==='waiting_configuration'?'配置后重试':'重试发送'}</button>`:''}</article>`;}).join('')||'<p class="muted">还没有通知。</p>';
}

function waitDetails(attempt){
  if(attempt?.implementation.kind==='approval'&&attempt.status==='approval')return `<div class="wait-description"><strong>等待用户审批</strong><button data-answer-approval="${esc(attempt.id)}">答复审批</button></div>`;
  if(!attempt?.wait)return '';
  const w=attempt.wait;
  return `<div class="wait-description"><strong>${attempt.implementation.kind==='timer'?'等待时间':'等待事件：'+esc(attempt.implementation.event)}</strong>${w.until?`<p>唤醒时间：${esc(new Date(w.until*1000).toLocaleString())}</p>`:''}${w.deadline?`<p>截止时间：${esc(new Date(w.deadline*1000).toLocaleString())}</p>`:''}${attempt.implementation.kind==='event'&&attempt.status==='waiting'?`<button data-complete-wait="${esc(attempt.task_id)}">提交事件 / 回复</button>`:''}</div>`;
}

document.addEventListener('click',e=>safely(async()=>{
  const el=e.target.closest('button');if(!el||!run)return;
  if(el.dataset.answerNotification||el.dataset.completeWait){
    const n=run.notifications.find(n=>n.id===el.dataset.answerNotification),task=run.tasks[el.dataset.completeWait],attempt=task&&run.executions.find(x=>x.id===task.execution_id),spec=n?.reply,tNode=task&&(attempt?attemptNode(attempt):taskNode(task)),output=tNode?.outputs||{},recs=attempt?attemptRecords(attempt):(task?.contract_id&&run.historical_contracts?.[task.contract_id]?.records)||run.loop_definition.records||{},schema=spec?.schema||{type:'object',properties:Object.fromEntries(Object.entries(output).map(([k,v])=>[k,recs[v.record_type]||{}])),required:Object.keys(output)};
    noticeDialog.innerHTML=`<form id="reply-notice-form"><div class="dialog-heading"><h2>${n?'回复询问':'提交等待的事件'}</h2><button type="button" class="close-dialog">×</button></div><p>${esc(n?.message||taskLabel(task))}</p><div id="event-reply-value">${valueField({},schema,'回复内容')}</div><button type="submit" class="primary">提交回复</button></form>`;
    noticeDialog.reply={run_id:run.id,event_id:randomKey(),name:spec?.event||attempt.implementation.event,key:spec?.key||attempt.wait.key,...(n?{notification_id:n.id}:{task_id:task.id})};
    if(noticeDialog.reply.key==null)delete noticeDialog.reply.key;
    noticeDialog.showModal();
  }
}));

document.addEventListener('submit',e=>{if(e.target.id!=='reply-notice-form')return;e.preventDefault();const btn=e.submitter||e.target.querySelector('button[type="submit"]');safely(()=>withButtonBusy(btn,async()=>{await platformCall('send_event',{...noticeDialog.reply,payload:readValue($('event-reply-value').firstElementChild)});noticeDialog.close();inspectSignature='';await refresh();}));});

function outletLabel(id){
  if(!id||id==='workspace')return '仅平台站内记录';
  if(id==='user')return '本次发送命令';
  if(id==='default')return '本次 Run 的通知出口';
  const hit=unifiedNotificationOutlets(notificationChannels).find(o=>o.id===id);
  return hit?.label||channelConfigMap(notificationChannels)[id]?.label||id||'仅平台站内记录';
}

document.addEventListener('click',event=>{
  const id=event.target.closest('[data-answer-approval]')?.dataset.answerApproval,attempt=run?.executions.find(e=>e.id===id);
  if(!attempt)return;
  const outputs=attemptNode(attempt)?.outputs||{},recs=attemptRecords(attempt),schema={type:'object',properties:Object.fromEntries(Object.entries(outputs).map(([k,v])=>[k,recs[v.record_type]||{}])),required:Object.keys(outputs)};
  noticeDialog.approval={run_id:run.id,execution_id:attempt.id,token:attempt.token};
  noticeDialog.innerHTML=`<form id="approval-reply-form"><div class="dialog-heading"><h2>答复审批</h2><button type="button" class="close-dialog">×</button></div><div id="approval-value">${valueField({},schema,'审批答复')}</div><button type="submit" class="primary">提交审批答复</button></form>`;noticeDialog.showModal();
});
document.addEventListener('submit',event=>{
  if(event.target.id!=='approval-reply-form')return;event.preventDefault();
  const btn=event.target.querySelector('[type=submit]');
  safely(()=>withButtonBusy(btn,async()=>{const a=noticeDialog.approval;await api(`runs/${a.run_id}/submit`,{execution_id:a.execution_id,token:a.token,envelope:{outputs:readValue($('approval-value').firstElementChild)}});noticeDialog.close();await refresh();}));
});
