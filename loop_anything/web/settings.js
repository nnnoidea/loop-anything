'use strict';
// Record-driven workspace. No domain-specific approval or event handling.
Object.assign(labels,{waiting_user:'等你处理',planned:'已安排',held:'等待人工放行',stale:'状态待确认',delivered:'已送达',sending:'发送中',pending:'待发送'});
function renderTimelineSettings(preserveSelection){
  const el=$('attention'),html=runIdleHint(run);
  updateMarkup(el,html,preserveSelection);
  return Boolean(el&&el.lastMarkup!==html);
}
function runIdleHint(value){
  const tasks=Object.values(value.tasks||{});
  if(value.status!=='running'||!tasks.length||value.settings.completion_rule!=null||value.settings.termination_signal||(value.agent_sessions||[]).length||(value.has_diagnostics||(value.diagnostics||[]).length)||(value.agent_tasks?.items||[]).length||!tasks.every(t=>['completed','skipped','cancelled'].includes(t.status)))return '';
  return '<div class="notice">当前所有任务都已结束，但这个 Run 没有自动结束规则，仍保持运行。需要继续时请在对话中让 Agent 安排下一步，或直接结束本次 Run。</div>';
}
const runIssueText={
  order_dependency_gap:'前置任务尚未完成',upstream_fault:'前置任务执行失败',dependency_gap:'缺少上游输出',
  skipped_dependency:'前置任务已跳过',dependency_cycle:'任务依赖出现循环',missing_implementation:'尚未选定执行方式',
  budget_exhausted:'任务次数已达上限',observation_error:'外部监控采集失败',invalid_input:'输入数据不可用',
  invalid_completion_rule:'结束条件配置无效'
};
function runAttentionItems(value){
  if(value.superseded_by||['completed','terminated','continued'].includes(value.status))return [];
  const issues=new Map(),attempts=new Map(value.executions.map(e=>[e.id,e]));
  for(const t of Object.values(value.tasks)){
    const e=attempts.get(t.execution_id),status=t.status;
    const note=value.task_dispositions?.[t.id]?.reason;
    const waitingEvent=e?.status==='waiting'&&e.implementation.kind==='event';
    const label=note?'等待用户处理':e?.observation_error?'外部监控采集失败':status==='fault'?'节点执行失败':status==='held'?'等待人工放行':
      status==='waiting_user'||status==='approval'?'等你确认':status==='stale'?'执行状态待确认':
      status==='unresolved'?'路由待决策':status==='decision'&&!e?.worker_active?'等待 Agent':waitingEvent?'等待外部事件':'';
    if(label)issues.set(t.id,{task_id:t.id,label,control:status==='held'&&!note,status,note});
  }
  for(const item of value.agent_tasks?.items||[]){
    const task=value.tasks[item.task_id],key=task?.id||item.id;
    if(issues.has(key))continue;
    if(item.kind==='task'&&(task?.status==='executing'||attempts.get(task?.execution_id)?.worker_active))continue;
    const label=item.kind==='request'?'用户请求':item.notification_id?'通知发送失败':item.kind==='task'?'等待 Agent':
      runIssueText[item.reason?.kind]||'运行状态待确认';
    issues.set(key,{task_id:task?.id,label,control:!!item.notification_id,note:item.kind==='request'?item.reason:''});
  }
  for(const item of value.agent_tasks?.waiting||[]){
    if(item.status==='waiting_configuration'&&item.notification_id)issues.set(item.id,{label:'通知渠道未配置',control:true});
  }
  if(value.agent_sessions?.some(owner=>owner.recovery_required))issues.set('session',{label:'Agent 会话待确认',note:'可在对话中让 Agent 检查并恢复会话。'});
  return [...issues.values()];
}
function runTaskLink(id,label){
  return `<a href="${esc(routeHash({type:'run',id:run.id,task:id}))}" data-route-link>${esc(label)}</a>`;
}
function taskDisplayName(task){
  return [taskLabel(task),task.spec.ref||task.spec.round].filter(Boolean).join(' · ');
}
function runTaskIssues(issues){
  if(!issues.length)return '<p class="empty-inline">当前没有待处理事项。</p>';
  return `<ul class="run-issue-list">${issues.map(item=>{
    const task=run.tasks[item.task_id];
    return `<li><div><strong>${esc(item.label)}</strong>${task?`<p>${esc(taskDisplayName(task))}</p>`:''}${item.note?`<p>${esc(item.note)}</p>`:''}</div>
      ${item.control?'<button data-tab="hooks">查看通知与控制</button>':task?runTaskLink(task.id,'查看节点'):''}</li>`;
  }).join('')}</ul>`;
}

const runActivityLabels={
  created:'创建 Run',completed:'运行完成',pause:'暂停运行',resume:'恢复运行',terminate:'终止运行',
  method_updated:'Loop 版本热更新',settings:'更新设置',agent_action_change:'任务调整',
  monitor_retry:'恢复监控检查',retry_applied:'执行重试',waiting_user:'等待人工处理',
  agent_failure_pause:'Agent 连续失败已暂停',gate:'门禁触发',release_gate:'门禁放行',
  budget_exhausted:'运行预算耗尽',transition:'状态流转',
};

function renderRunActivityHTML(){
  const list=Array.isArray(run.history)?run.history:[];
  const total=Number(run.history_total||list.length);
  if(!list.length)return '<p class="empty-inline">暂无执行活动记录。</p>';
  const heading=total>list.length
    ?`显示最近 ${list.length} / 共 ${total} 条执行活动记录（按时间倒序）`
    :`共 ${total} 条执行活动记录（按时间倒序）`;
  return `<div class="run-activity-wrap"><p class="run-notification-outlet">${heading}</p><ul class="run-issue-list">${list.map(item=>{
    const task=item.task_id?run.tasks?.[item.task_id]:null;
    const kindLbl=runActivityLabels[item.kind]||item.kind;
    const sub=[item.operation,item.event].filter(Boolean).join(' · ');
    const ts=item.at?new Date(item.at*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}):'';
    return `<li><div><strong>${esc(kindLbl)}${sub?` · ${esc(sub)}`:''}</strong>${task?`<p>${esc(taskDisplayName(task))}</p>`:''}${item.note?`<p>${esc(item.note)}</p>`:''}</div><div style="text-align:right">${ts?`<small class="muted mono" style="display:block;margin-bottom:4px">${esc(ts)}</small>`:''}${task?runTaskLink(task.id,'查看节点'):''}</div></li>`;
  }).join('')}</ul></div>`;
}

function renderRunPanel(tab,issues,detailError){
  if(tab==='task-history')return renderTaskHistory(detailError);
  if(tab==='tasks')return runTaskIssues(issues);
  if(tab==='activity')return renderRunActivityHTML();
  const ended=['completed','terminated','continued'].includes(run.status);
  const held=run.hook_firings.filter(f=>f.status==='held').map(f=>{
    const task=run.tasks[f.tasks];
    return `<div class="task-card">等待人工放行${task?' · '+runTaskLink(task.id,taskDisplayName(task)):''} <button class="primary" data-release-gate="${esc(f.id)}" ${ended?'disabled':''}>放行并继续</button></div>`;
  }).join('');
  return `<p class="run-notification-outlet">通知渠道 · ${esc(outletLabel(runNotificationRoute(run)))}</p>`+
    held+notificationCards()+noticeScheduleHTML(run,run.settings.bindings||{});
}
document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button'),d=button?.dataset;if(!d||!run)return;
  if(d.releaseGate)await withButtonBusy(button,async()=>{await api(`runs/${run.id}/command`,{action:'release_gate',hook_firing:d.releaseGate});await refresh();});
  else if(d.retryNotification)await withButtonBusy(button,async()=>{await api(`runs/${run.id}/command`,{action:'retry_notification',notification_id:d.retryNotification});await refresh();});
}));
