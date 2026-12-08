'use strict';
// Record-driven workspace. No domain-specific approval or event handling.
Object.assign(labels,{waiting_user:'等你处理',planned:'已安排',held:'等待人工放行',stale:'状态待确认',delivered:'已送达',sending:'发送中',pending:'待发送'});
function renderTimelineSettings(preserveSelection){updateMarkup($('attention'),runIdleHint(run),preserveSelection);}
function runIdleHint(value){
  const tasks=Object.values(value.tasks||{});
  if(value.status!=='running'||value.identity_read_only||!tasks.length||value.settings.completion_rule!=null||value.settings.termination_signal||(value.agent_sessions||[]).length||(value.has_diagnostics||(value.diagnostics||[]).length)||(value.agent_tasks?.items||[]).length||!tasks.every(t=>['completed','skipped','cancelled'].includes(t.status)))return '';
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

function renderRunPanel(tab,issues,detailError){
  if(tab==='task-history')return renderTaskHistory(detailError);
  if(tab==='tasks')return runTaskIssues(issues);
  const ended=run.identity_read_only||['completed','terminated','continued'].includes(run.status);
  const held=run.hook_firings.filter(f=>f.status==='held').map(f=>{
    const task=run.tasks[f.tasks];
    return `<div class="task-card">等待人工放行${task?' · '+runTaskLink(task.id,taskDisplayName(task)):''} <button class="primary" data-release-gate="${esc(f.id)}" ${ended?'disabled':''}>放行并继续</button></div>`;
  }).join('');
  return `<p class="run-notification-outlet">通知渠道 · ${esc(outletLabel(runNotificationRoute(run)))}</p>`+
    held+notificationCards()+noticeScheduleHTML(run,run.settings.bindings||{});
}
document.addEventListener('click',event=>safely(async()=>{
  const d=event.target.closest('button')?.dataset;if(!d||!run)return;
  if(d.releaseGate)await api(`runs/${run.id}/command`,{action:'release_gate',hook_firing:d.releaseGate});
  else if(d.retryNotification)await api(`runs/${run.id}/command`,{action:'retry_notification',notification_id:d.retryNotification});
  else return;
  await refresh();
}));
