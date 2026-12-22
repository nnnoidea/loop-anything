'use strict';
let notificationChannels={revision:0,channels:{},owner_defaults:{}};
function channelConfigMap(src=notificationChannels){
  if(src?.channel_configs&&typeof src.channel_configs==='object'&&!Array.isArray(src.channel_configs))return src.channel_configs;
  if(Array.isArray(src?.channels))return Object.fromEntries(src.channels.filter(c=>c?.id).map(c=>[c.id,c]));
  if(src?.channels&&typeof src.channels==='object')return src.channels;
  return {};
}
function isBlankCcChannel(c){
  return Boolean((c?.cc_connect||c?.kind==='cc_connect'||c?.adapter_kind==='cc_connect')&&!String(c?.destination??'').trim());
}
function unifiedNotificationOutlets(src=notificationChannels){
  const list=[];const seen=new Set();
  const push=item=>{
    if(!item?.id||seen.has(item.id)||isBlankCcChannel(item))return;
    seen.add(item.id);
    list.push({
      id:String(item.id),
      label:String(item.label||item.id),
      kind:item.kind||(String(item.id).startsWith('conversation:')?'conversation':'channel'),
      is_group:Boolean(item.is_group||item.chat_type==='group'),
      owner:item.owner||'',
      chat_type:item.chat_type||(item.is_group?'group':'p2p'),
      project:item.project||'',
    });
  };
  if(Array.isArray(src?.outlets)){
    for(const o of src.outlets)push(o);
    return list;
  }
  for(const [id,c] of Object.entries(channelConfigMap(src))){
    if(!isBlankCcChannel(c))push({id,label:c?.label||id,kind:'channel',is_group:Boolean(c?.is_group)});
  }
  return list;
}
function runNotificationRoute(r){return r.settings.notification_route||(r.settings.has_notification_command||r.settings.notification_command?.length?'user':'workspace');}
function outletOptions(selected='default',withDefault=true,portable=false){
  const unified=portable?[]:unifiedNotificationOutlets(notificationChannels);
  const values={
    ...(withDefault?{default:'本次运行默认出口'}:{}),
    workspace:'平台通知区',
    ...(!portable?{user:'沿用本次发送命令'}:{}),
    ...Object.fromEntries(unified.map(o=>[o.id,o.label])),
  };
  if(selected&&!Object.hasOwn(values,selected))values[selected]=selected+'（尚未配置）';
  return Object.entries(values).map(([id,label])=>`<option value="${esc(id)}" ${id===selected?'selected':''}>${esc(label)}</option>`).join('');
}
async function loadNotificationChannels(){
  notificationChannels=await api('notification-channels');
  document.querySelectorAll('[data-outlet-select]').forEach(el=>el.innerHTML=outletOptions(el.value||'workspace',el.dataset.outletSelect!=='run'));
  return notificationChannels;
}
const outletDialog=document.createElement('dialog');outletDialog.id='outlet-dialog';outletDialog.innerHTML='<div class="dialog-heading"><h2>飞书接入与通知出口</h2><button class="close-dialog" aria-label="关闭">×</button></div><p class="small muted">平台通知区默认可用；外部接入仅保存在当前机器，不会随 Loop 分享。</p><div id="outlet-list"></div><button id="add-outlet">＋ 添加固定出口</button><button class="primary" id="save-outlets">保存固定出口</button>';document.body.append(outletDialog);
function ccBotOptions(selected){const key=selected?JSON.stringify(selected):'';const bots=notificationChannels.cc_connect?.bots||[];let values=bots.map(b=>({key:JSON.stringify({project:b.project,platform:b.platform}),label:b.label,disabled:!b.selectable}));if(key&&!values.some(b=>b.key===key))values.push({key,label:'已保存（当前配置中未发现）',disabled:false});return '<option value="">请选择 Bot</option>'+values.map(b=>`<option value="${esc(b.key)}" ${b.key===key?'selected':''} ${b.disabled?'disabled':''}>${esc(b.label)}${b.disabled?'（同项重复，无法唯一选择）':''}</option>`).join('');}
function renderCCConnection(){const state=notificationChannels.cc_connect||{},c=state.connection||{};let el=$('cc-connection');if(!el){el=document.createElement('section');el.id='cc-connection';$('outlet-list').before(el);}el.innerHTML=`<h3>本机 cc-connect 接入（飞书 / 微信等）</h3><p class="small muted">填好本机运行的 cc-connect 配置文件路径即可自动发现 Bot；读取配置不会发消息，也不会重启桥接。</p><label>配置文件路径（config.toml）<input id="cc-config" value="${esc(c.config_path||'')}" placeholder="例如：/Users/you/.cc-connect/config.toml"></label><label>可执行文件（可选）<input id="cc-executable" value="${esc(c.executable||'')}" placeholder="留空自动从 PATH 查找 cc-connect"></label><label>数据目录覆盖（可选）<input id="cc-data" value="${esc(c.data_dir||'')}" placeholder="留空则沿用配置文件或 cc-connect 默认目录"></label><button id="save-cc-connection">保存接入并发现 Bot</button>${state.error?`<p role="alert">${esc(state.error)}</p>`:''}<p>${(state.bots||[]).map(b=>esc(b.label)+(b.selectable?'':'（同项目同渠道重复，无法选择）')).join('、')||'尚未发现 Bot'}</p>`;}
function outletRow(id='',c={}){return `<section class="outlet-row"><div class="candidate-identity"><label>出口标识<input data-outlet-id value="${esc(id)}" placeholder="work-chat"></label><label>显示名称<input data-outlet-label value="${esc(c.label||'')}"></label></div><div class="candidate-identity"><label>渠道<select data-outlet-channel>${[...new Set(['飞书','微信','其他','cc-connect',...(c.channel?[c.channel]:[])])].map(v=>`<option ${(c.channel||'其他')===v?'selected':''}>${esc(v)}</option>`).join('')}</select></label><label>发送方式<select data-outlet-adapter><option value="command" ${!c.cc_connect?'selected':''}>通用通知命令 / 旧出口</option><option value="cc-connect" ${c.cc_connect?'selected':''}>cc-connect</option></select></label></div><label data-cc-bot-field ${c.cc_connect?'':'hidden'}>cc-connect Bot<select data-outlet-bot>${ccBotOptions(c.cc_connect)}</select></label><label data-command-field ${c.cc_connect?'hidden':''}>发送身份 / 项目<input data-outlet-identity value="${esc(c.identity||'')}" placeholder="cc-connect project，或适配器识别的身份"></label><label>接收位置 / 会话（Agent Bot 映射可留空）<input data-outlet-destination value="${esc(c.destination||'')}" placeholder="cc-connect session，或适配器识别的目的地"></label><label data-command-field ${c.cc_connect?'hidden':''}>发送命令（每行一个参数，或 JSON 数组）<textarea data-outlet-command rows="4">${esc(argvText(c.command||[]))}</textarea></label><p class="small muted">通用适配器从通知 JSON 的 outlet.identity / destination 读取身份和目的地。cc-connect 直接选择本机已发现的 Bot，无需填写发送命令，桥接需已连接目标渠道。用于具名 Agent Bot 映射时，通知跟随原聊天，接收位置可留空；话题通知需启用桥接的话题隔离。</p><div class="candidate-identity"><label data-command-field ${c.cc_connect?'hidden':''}>工作目录（可选）<input data-outlet-cwd value="${esc(c.cwd||'')}"></label><label data-command-field ${c.cc_connect?'hidden':''}>发送超时秒数<input data-outlet-timeout type="number" min="1" value="${esc(c.timeout||30)}"></label></div><button data-remove-outlet>移除此出口</button></section>`;}
document.addEventListener('change',e=>{if(e.target.matches('[data-outlet-adapter]')){const row=e.target.closest('.outlet-row'),cc=e.target.value==='cc-connect';row.querySelector('[data-cc-bot-field]').hidden=!cc;row.querySelectorAll('[data-command-field]').forEach(el=>el.hidden=cc);}});
document.addEventListener('click',e=>safely(async()=>{const el=e.target.closest('button');if(!el)return;
 if(el.id==='notification-outlets'||el.hasAttribute('data-open-cc-connect')){await loadNotificationChannels();renderCCConnection();$('outlet-list').innerHTML=Object.entries(channelConfigMap(notificationChannels)).map(([id,c])=>outletRow(id,c)).join('');outletDialog.showModal();if(el.hasAttribute('data-open-cc-connect'))$('cc-config')?.focus();}
 if(el.id==='save-cc-connection'){const connection={config_path:$('cc-config').value};if($('cc-executable').value)connection.executable=$('cc-executable').value;if($('cc-data').value)connection.data_dir=$('cc-data').value;await platformCall('notifications_config',{action:'configure_cc_connect',revision:notificationChannels.cc_connect.revision,connection});await loadNotificationChannels();renderCCConnection();document.querySelectorAll('[data-outlet-bot]').forEach(el=>{const old=el.value;el.innerHTML=ccBotOptions(old?JSON.parse(old):null);});if(page==='settings'&&activeRoute.tab==='notifications')await renderSettings('notifications');toast('已更新本机 Bot 列表');}
 if(el.id==='add-outlet')$('outlet-list').insertAdjacentHTML('beforeend',outletRow());
 if(el.hasAttribute('data-remove-outlet'))el.closest('.outlet-row').remove();
 if(el.id==='save-outlets'){const channels={};for(const row of $('outlet-list').children){const get=k=>row.querySelector('[data-outlet-'+k+']').value,id=get('id').trim();if(!id||Object.hasOwn(channels,id))throw new Error('出口标识不能为空或重复');const c=get('adapter')==='cc-connect'?{label:get('label'),destination:get('destination'),cc_connect:JSON.parse(get('bot')||'null')}:{label:get('label'),channel:get('channel'),identity:get('identity'),destination:get('destination'),command:readArgv(get('command')),timeout:Number(get('timeout'))};if(get('adapter')!=='cc-connect'&&get('cwd'))c.cwd=get('cwd');channels[id]=c;}await platformCall('notifications_config',{action:'set_channels',revision:notificationChannels.revision,channels});await loadNotificationChannels();outletDialog.close();if(page==='settings'&&activeRoute.tab==='notifications')await renderSettings('notifications');toast('通知出口已保存');}
}));
const noticeDialog=document.createElement('dialog');noticeDialog.id='notice-dialog';document.body.append(noticeDialog);
function notificationCards(){return run.notifications.map(n=>`<article class="notification-card"><div class="task-detail-heading"><strong>${esc(n.message)}</strong>${badge(n.status)}</div><p class="small muted">${esc(n.sender?.label||(n.route==='workspace'?'平台通知区':n.route))} · ${esc(taskTime(n.at))}${n.tasks?' · '+esc(run.loop_definition.nodes[run.tasks[n.tasks]?.spec.node]?.label||n.tasks):''}</p>${n.reply?`<p class="small">需要回复 · ${run.events.some(e=>e.name===n.reply.event&&e.key===n.reply.key)?'已收到回复':'等待回复'}</p><button data-answer-notification="${esc(n.id)}" ${['completed','terminated'].includes(run.status)?'disabled':''}>回复此询问</button>`:''}${['fault','waiting_configuration'].includes(n.status)?`<button data-retry-notification="${esc(n.id)}">${n.status==='waiting_configuration'?'配置后重试':'重试发送'}</button>`:''}</article>`).join('')||'<p class="muted">还没有通知。</p>';}
function waitDetails(attempt){if(attempt?.implementation.kind==='approval'&&attempt.status==='approval')return `<div class="wait-description"><strong>等待用户审批</strong><button data-answer-approval="${esc(attempt.id)}">答复审批</button></div>`;if(!attempt?.wait)return '';const w=attempt.wait;return `<div class="wait-description"><strong>${attempt.implementation.kind==='timer'?'等待时间':'等待事件：'+esc(attempt.implementation.event)}</strong>${w.until?`<p>唤醒时间：${esc(new Date(w.until*1000).toLocaleString())}</p>`:''}${w.deadline?`<p>截止时间：${esc(new Date(w.deadline*1000).toLocaleString())}</p>`:''}${attempt.implementation.kind==='event'&&attempt.status==='waiting'?`<button data-complete-wait="${esc(attempt.task_id)}">提交事件 / 回复</button>`:''}</div>`;}
document.addEventListener('click',e=>safely(async()=>{const el=e.target.closest('button');if(!el||!run)return;
 if(el.dataset.answerNotification||el.dataset.completeWait){const n=run.notifications.find(n=>n.id===el.dataset.answerNotification),task=run.tasks[el.dataset.completeWait],attempt=task&&run.executions.find(x=>x.id===task.execution_id),spec=n?.reply,output=task&&run.loop_definition.nodes[task.spec.node].outputs,schema=spec?.schema||{type:'object',properties:Object.fromEntries(Object.entries(output||{}).map(([k,v])=>[k,run.loop_definition.records[v.record_type]])),required:Object.keys(output||{})};noticeDialog.innerHTML=`<form id="reply-notice-form"><div class="dialog-heading"><h2>${n?'回复询问':'提交等待的事件'}</h2><button type="button" class="close-dialog">×</button></div><p>${esc(n?.message||taskLabel(task))}</p><div id="event-reply-value">${valueField({},schema,'回复内容')}</div><button class="primary">提交回复</button></form>`;noticeDialog.reply={run_id:run.id,event_id:randomKey(),name:spec?.event||attempt.implementation.event,key:spec?.key||attempt.wait.key,...(n?{notification_id:n.id}:{task_id:task.id})};if(noticeDialog.reply.key==null)delete noticeDialog.reply.key;noticeDialog.showModal();}
}));
document.addEventListener('submit',e=>{if(e.target.id!=='reply-notice-form')return;e.preventDefault();safely(async()=>{await platformCall('send_event',{...noticeDialog.reply,payload:readValue($('event-reply-value').firstElementChild)});noticeDialog.close();inspectSignature='';await refresh();});});
loadNotificationChannels().catch(()=>{});

function outletLabel(id){
  if(!id||id==='workspace')return '平台通知区';
  if(id==='user')return '本次发送命令';
  if(id==='default')return '本次 Run 的通知出口';
  const hit=unifiedNotificationOutlets(notificationChannels).find(o=>o.id===id);
  if(hit)return hit.label;
  const map=channelConfigMap(notificationChannels);
  return map[id]?.label||id||'平台通知区';
}

// User approval is a Run operation; it is not manual submission on behalf of an Agent.
document.addEventListener('click',event=>{
  const id=event.target.closest('[data-answer-approval]')?.dataset.answerApproval,attempt=run?.executions.find(e=>e.id===id);
  if(!attempt)return;
  const outputs=run.loop_definition.nodes[attempt.node].outputs,schema={type:'object',properties:Object.fromEntries(Object.entries(outputs).map(([k,v])=>[k,run.loop_definition.records[v.record_type]])),required:Object.keys(outputs)};
  noticeDialog.approval={run_id:run.id,execution_id:attempt.id,token:attempt.token};
  noticeDialog.innerHTML=`<form id="approval-reply-form"><div class="dialog-heading"><h2>答复审批</h2><button type="button" class="close-dialog">×</button></div><div id="approval-value">${valueField({},schema,'审批答复')}</div><button type="submit" class="primary">提交审批答复</button></form>`;noticeDialog.showModal();
});
document.addEventListener('submit',event=>{
  if(event.target.id!=='approval-reply-form')return;event.preventDefault();
  safely(async()=>{const a=noticeDialog.approval;await api(`runs/${a.run_id}/submit`,{execution_id:a.execution_id,token:a.token,envelope:{outputs:readValue($('approval-value').firstElementChild)}});noticeDialog.close();await refresh();});
});
