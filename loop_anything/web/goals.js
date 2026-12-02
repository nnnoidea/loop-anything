'use strict';

function needStatus(n){
  if(n.report)return '上游已回报';
  if(n.producer_stopped)return '本次执行已结束，未提交该版本';
  if(n.target)return '等待上游回报';
  if(n.status==='withdrawn')return '已撤回';
  return '公开需求';
}
const goalKinds = {result:'成果',progress:'进展',decision:'决定'};
const goalDeliveryStatus = {pending:'待发送',sending:'发送中',delivered:'已送达',failed:'未送达',unknown:'送达情况待核实',superseded:'已有新进展'};
let goalView = null, goalRead = 0, lastGoalRefresh = 0;

function goalButton(action, label, id='', primary=false){
  return `<button type="button" data-goal-action="${action}" data-ident="${esc(id)}"${primary?' class="primary"':''}>${esc(label)}</button>`;
}
function goalPanel(title, content){
  return `<section class="goal-panel"><h3>${esc(title)}</h3>${content}</section>`;
}
function goalMemberNames(view=goalView){
  const levels=[...(view?.ancestors||[]),view?.goal].filter(Boolean);
  return [...new Set(levels.flatMap(g=>g.members.map(m=>m.name)))];
}
function goalRows(rows){
  return rows.map(g=>`<article class="goal-row"><strong>${navLink({type:'goals',id:g.id},g.title)}</strong><p>${esc(g.objective)}</p></article>`).join('');
}
function artifactHTML(value){
  if(!value)return '';
  try{
    const url=new URL(value);
    if(['http:','https:'].includes(url.protocol))return `<a href="${esc(url.href)}" target="_blank" rel="noopener noreferrer">${esc(value)}</a>`;
  }catch{}
  return `<code>${esc(value)}</code>`;
}
const goalEvidenceByView = new WeakMap();
function goalEvidence(view){
  if(goalEvidenceByView.has(view))return goalEvidenceByView.get(view);
  const goals=new Map(view.tree_goals.map(g=>[g.id,g]));
  const paths=new Map();
  function path(id){
    if(!paths.has(id)){
      const g=goals.get(id);
      paths.set(id,g.parent_goal_id?[...path(g.parent_goal_id),g]:[g]);
    }
    return paths.get(id);
  }
  const byId=new Map(), byTitle=new Map(), labels=new Map();
  for(const r of view.results){
    byId.set(r.id,r);
    byTitle.set(r.title,(byTitle.get(r.title)||0)+1);
    const target=path(r.goal_id);
    const from=r.goal_id===view.goal.id?'':target.map(g=>g.title).join(' / ')+' · ';
    const label=from+r.title+' · '+r.author;
    if(!labels.has(label))labels.set(label,[]);
    labels.get(label).push(r);
  }
  const names=new Map();
  for(const [label,rows] of labels){
    for(const r of rows){
      const detail=r.record?`${r.record.id} v${r.record.revision}`:r.summary.replace(/\s+/g,' ').slice(0,48);
      names.set(r.id,rows.length===1?label:`${label} · ${detail} · ${r.id.slice(-8)}`);
    }
  }
  const index={path,byId,byTitle,names};
  goalEvidenceByView.set(view,index);
  return index;
}
function goalResultLabel(row,view=goalView){
  return goalEvidence(view).names.get(row.id);
}
function goalResultOptions(rows,view=goalView){
  return rows.map(r=>goalOption(r.id,goalResultLabel(r,view))).join('');
}
function goalResultsHTML(view){
  const owned=[],descendants=new Map(),index=goalEvidence(view);
  for(const r of [...view.results].reverse()){
    if(r.goal_id===view.goal.id)owned.push(r);
    else if(index.path(r.goal_id).some(g=>g.id===view.goal.id)){
      if(!descendants.has(r.goal_id))descendants.set(r.goal_id,[]);
      descendants.get(r.goal_id).push(r);
    }
  }
  const groups=[...descendants].map(([id,rows])=>{
    const path=index.path(id);
    const from=path.slice(path.findIndex(g=>g.id===view.goal.id)+1).map(g=>g.title).join(' / ');
    return `<section class="goal-evidence-group"><h4>${navLink({type:'goals',id},from)}</h4>${rows.map(r=>resultHTML(r,view)).join('')}</section>`;
  });
  return owned.map(r=>resultHTML(r,view)).join('')+groups.join('')||'<p class="muted">还没有发布成果或进展。</p>';
}
function resultHTML(row,view=goalView,showOrigin=false){
  const ref=row.record;
  const source=row.timeline_id||ref?.timeline_id;
  return `<article class="goal-row" id="${esc(row.id)}"><strong>${esc(row.title)}</strong>
    ${showOrigin?`<small>来源目标 · ${esc(goalEvidence(view).path(row.goal_id).map(g=>g.title).join(' / '))}</small>`:''}
    <small>${esc(goalKinds[row.kind])} · ${esc(row.author)} · ${esc(runDate(row.at))}</small><p>${esc(row.summary)}</p>
    ${artifactHTML(row.artifact)} ${source?navLink({type:'timeline',id:source},'来源 Timeline'):''}
    ${ref?goalButton('record',`${ref.id} · v${ref.revision}`,row.id):''}
    ${(row.source_result_ids||[]).map(id=>sourceLink(id,view)).join(' ')}</article>`;
}
function sourceLink(id,view=goalView){
  const index=goalEvidence(view),row=index.byId.get(id);
  return row?goalButton('source',index.byTitle.get(row.title)>1?goalResultLabel(row,view):row.title,id):esc(id);
}
function needReportHTML(need){
  const report=need.report;
  if(!report)return '';
  const status={completed:'已完成',skipped:'已跳过'};
  const conclusion=Object.hasOwn(status,report.status)?status[report.status]:report.status;
  const locations=report.locations;
  return `<div class="need-report">
    ${conclusion?`<p>上游结论 · <b>${esc(conclusion)}</b></p>`:''}
    ${report.summary?`<p>${esc(report.summary)}</p>`:''}
    ${locations?`<p>${locations.length?'产物位置 · '+locations.map(artifactHTML).join(' '):'未提供产物位置'}</p>`:''}
    <button type="button" data-need-report="${esc(JSON.stringify(need.target))}">查看完整回报</button></div>`;
}
function needHTML(need){
  const ref=need.target;
  const reminders=goalView.notices.filter(n=>n.need_id===need.id);
  return `<article class="goal-row goal-need" id="${esc(need.id)}" tabindex="-1">
    <strong>${esc(need.text)}</strong><small>${esc(needStatus(need))} · ${esc(need.requester)} · ${esc(runDate(need.updated_at))}</small>
    ${ref?`<p>${navLink({type:'timeline',id:ref.timeline_id},'来源 Timeline')} · ${esc(ref.id)} · v${esc(ref.revision)}
    </p>${needReportHTML(need)}`:''}
    ${need.consumer_timeline_id?navLink({type:'timeline',id:need.consumer_timeline_id},'查看下游任务'):''}
    ${need.result_id?`<p>相关成果 · ${sourceLink(need.result_id)}</p>`:''}
    ${reminders.length?`<details><summary>通知记录</summary>${reminders.map(n=>`<p>${esc(n.route)} · ${esc(goalDeliveryStatus[n.status])} ${esc(n.error)}
      ${['failed','unknown'].includes(n.status)&&n.revision===need.revision?goalButton('retry','重试提醒',n.id):''}</p>`).join('')}</details>`:''}</article>`;
}
async function showGoals(route, background=false){
  const serial=++goalRead;
  const data=route.id?await platformCall('read_work_goal',{goal_id:route.id}):await platformCall('list_work_goals');
  if(serial!==goalRead||page!=='goals'||routeHash(activeRoute)!==routeHash(route))return;
  goalView=data;
  const goal=data.goal;
  $('goals-title').textContent=goal?.title||'协作目标';
  updateMarkup($('goal-parents'),goal?[navLink({type:'goals'},'全部目标'),...data.ancestors.map(p=>navLink({type:'goals',id:p.id},p.title))].join(' / '):'');
  updateMarkup($('goal-actions'),goal?goalButton('edit','编辑目标')+goalButton('new','添加子目标')+goalButton('need','发布需求')+goalButton('publish','发布成果','',true):goalButton('new','新建目标','',true));
  const roots=data.goals.filter(g=>!g.parent_goal_id);
  const scope=goal?[...data.ancestors,goal].filter(g=>g.constraints).map(g=>`<p><b>${esc(g.title)}</b> · ${esc(g.constraints)}</p>`).join(''):'';
  const markup=goal?goalPanel('目标',`<p>${esc(goal.objective)}</p>${scope?`<h4>适用限制</h4>${scope}`:''}
    ${goalMemberNames().length?`<p>参与者 · ${goalMemberNames().map(esc).join('、')}</p>`:''}`)+
    (data.goals.length?goalPanel('子目标',goalRows(data.goals)):'')+
    (data.timelines.length?goalPanel('具体任务',data.timelines.map(t=>`<article class="goal-row">${navLink({type:'timeline',id:t.id},t.title||t.objective||t.id)}
      ${t.activity.run_status?badge(t.activity.run_status):''}
      ${t.activity.progress?`<small>${esc(runDate(t.activity.progress.at))} · ${esc(t.activity.progress.text)}</small>`:''}</article>`).join('')):'')+
    goalPanel('需求',data.needs.map(needHTML).join('')||'<p class="muted">还没有协作需求。</p>')+
    goalPanel('成果与进展',goalResultsHTML(data)):
    goalPanel('团队目标',goalRows(roots)||'<p class="muted">创建一个目标，邀请成员发布成果或提出需求。</p>');
  updateMarkup($('goals-content'),markup);
  if(route.need&&!background)requestAnimationFrame(()=>document.getElementById(route.need)?.focus());
  lastGoalRefresh=Date.now();
}
async function refreshGoals(){
  if($('goal-dialog').open||Date.now()-lastGoalRefresh<6000)return;
  lastGoalRefresh=Date.now();
  await showGoals(activeRoute,true);
}
let needBoardData={needs:[],goals:[]}, needBoardRead=0, boardRefreshedAt=0;
function renderNeedsBoard(){
  const {goals,needs}=needBoardData;
  const selected=activeRoute.id||'';
  const goalSelect=$('board-goal'), personSelect=$('board-person');
  const people=[...new Set(needs.map(n=>n.requester))].sort((a,b)=>a.localeCompare(b,'zh'));
  const person=people.includes(personSelect.value)?personSelect.value:'';
  updateMarkup(goalSelect,goalOption('','全部目标')+goals.map(g=>goalOption(g.id,g.title)).join(''));
  updateMarkup(personSelect,goalOption('','全部发布人')+people.map(name=>goalOption(name,name)).join(''));
  goalSelect.value=selected;
  personSelect.value=person;
  const parents=new Map(goals.map(g=>[g.id,g.parent_goal_id]));
  function inScope(id){
    if(!selected)return true;
    for(let goal=id;goal;goal=parents.get(goal))if(goal===selected)return true;
    return false;
  }
  const visible=needs.filter(n=>inScope(n.goal_id)&&(!person||n.requester===person));
  function card(n){
    const link=navLink({type:'goals',id:n.goal_id,need:n.id},n.text);
    return `<article class="need-card" data-board-need="${esc(n.id)}">
      <small>${navLink({type:'goals',id:n.goal_id},n.goal_title)}</small><h3>${link}</h3>
      <p>${esc(n.requester)} · ${esc(runDate(n.updated_at))}</p>
      ${n.target?`<p>${esc(needStatus(n))} · ${esc(n.target.id)} · v${esc(n.target.revision)}</p>${needReportHTML(n)}`:n.status==='withdrawn'?'<small>已撤回</small>':''}</article>`;
  }
  const markup=[['posted','公开需求'],['target','产物等待']].map(([key,title])=>{
    const items=visible.filter(n=>key==='target'?n.target:!n.target);
    return `<section class="need-lane" data-lane="${key}" aria-label="${title}"><header><h2>${title}</h2><span>${items.length}</span></header>
      ${items.length?items.map(card).join(''):'<p class="need-empty">暂无需求</p>'}</section>`;
  }).join('');
  updateMarkup($('needs-board'),markup);
  updateMarkup($('board-new'),goals.length?'<button class="primary" data-board-action="new">发布需求</button>':navLink({type:'goals'},'前往协作目标 →'));
}
async function showNeedsBoard(route,background=false){
  if(background&&($('goal-dialog').open||Date.now()-boardRefreshedAt<6000))return;
  const serial=++needBoardRead;
  boardRefreshedAt=Date.now();
  const data=await platformCall('list_goal_needs');
  if(serial!==needBoardRead||page!=='needs'||routeHash(activeRoute)!==routeHash(route))return;
  needBoardData=data;
  renderNeedsBoard();
}
$('board-goal').addEventListener('change',e=>safely(()=>navigateTo({type:'needs',id:e.target.value})));
$('board-person').addEventListener('change',renderNeedsBoard);
document.addEventListener('click',e=>{
  const button=e.target.closest('[data-board-action]');
  if(!button||page!=='needs')return;
  safely(async()=>{
    await chooseNeedGoal(needBoardData.goals,activeRoute.id);
  });
});

async function chooseNeedGoal(goals,goalId,consumerId){
  if(!goalId&&goals.length===1)goalId=goals[0].id;
  if(!goalId){
    const form=goalDialog('选择需求所属目标',goals.map(g=>`<button type="button" data-need-goal="${esc(g.id)}">${esc(g.title)}</button>`).join(''));
    form.addEventListener('click',e=>{
      if(e.target.dataset.needGoal)safely(()=>chooseNeedGoal(goals,e.target.dataset.needGoal,consumerId));
    });
    return;
  }
  const serial=navigationSerial;
  const view=await platformCall('read_work_goal',{goal_id:goalId});
  if(serial===navigationSerial)showNeedForm(view,consumerId);
}

document.addEventListener('click',e=>safely(async()=>{
  const create=e.target.closest('[data-task-dependency]');
  if(create){
    const timelineId=create.dataset.taskDependency;
    let goals=[];
    if(!create.dataset.goalId){
      const data=await platformCall('list_work_goals');
      if(page!=='timeline'||activeRoute.id!==timelineId)return;
      goals=data.goals.filter(g=>g.timeline_ids.includes(timelineId));
      if(!goals.length)goals=data.goals;
    }
    await chooseNeedGoal(goals,create.dataset.goalId,timelineId);
  }
  const button=e.target.closest('[data-need-report]');
  if(button){
    const ref=JSON.parse(button.dataset.needReport),serial=navigationSerial;
    const {record}=await platformCall('read_work_result',ref);
    if(serial!==navigationSerial)return;
    goalDialog(ref.id+' · v'+ref.revision,typeof record.value==='string'?artifactHTML(record.value):resultView(record.value));
  }
}));
function field(label, html){
  return `<label>${esc(label)}${html}</label>`;
}
function input(name,value='',required=false){
  return `<input name="${name}" value="${esc(value)}"${required?' required':''}>`;
}
function area(name,value='',required=false){
  return `<textarea name="${name}" rows="3"${required?' required':''}>${esc(value)}</textarea>`;
}
function goalOption(value,label,selected=false){
  return `<option value="${esc(value)}"${selected?' selected':''}>${esc(label)}</option>`;
}
function goalDialog(title, body, submit, button='保存'){
  const dialog=$('goal-dialog');
  if(dialog.open)dialog.close();
  dialog.innerHTML=`<form><div class="dialog-heading"><h2>${esc(title)}</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div>
    <div class="goal-fields">${body}</div><p role="alert" class="goal-error"></p><div class="toolbar">${submit?`<button class="primary">${esc(button)}</button>`:''}</div></form>`;
  const form=dialog.querySelector('form');
  form.querySelector('.close-dialog').onclick=()=>dialog.close();
  form.onsubmit=async event=>{
    event.preventDefault();
    if(!submit||form.dataset.saving)return;
    form.dataset.saving='yes';
    const save=form.querySelector('button.primary');
    save.disabled=true;
    const error=form.querySelector('[role=alert]');
    error.textContent='';
    try{
      const route=await submit(new FormData(form));
      dialog.close();
      if(route)await navigateTo(route);
      else if(page==='goals')await showGoals(activeRoute,true);
      else if(page==='needs')await showNeedsBoard(activeRoute);
      else if(page==='timeline')await refreshObservations(true);
    }catch(e){error.textContent=e.message;}finally{save.disabled=false;delete form.dataset.saving;}
  };
  dialog.showModal();
  return form;
}
function timelineOptionLabel(t){
  if(!t.duplicate_title)return t.title||t.id;
  const objective=(t.objective||'').trim().slice(0,50);
  return [t.title,objective!==t.title?objective:'',t.id.replace(/^timeline-/,'')].filter(Boolean).join(' · ');
}
async function timelinePicker(form, selected){
  const box=form.querySelector('[data-timeline-picker]');
  const select=box.querySelector('select'), more=box.querySelector('button');
  let offset=0;
  const add=async()=>{
    more.disabled=true;
    try{
      const data=await platformCall('list_timelines',{offset,limit:50});
      for(const t of data.timelines){
        const present=[...select.options].find(o=>o.value===t.id);
        const label=timelineOptionLabel(t);
        if(present)present.textContent=label;
        else select.add(new Option(label,t.id,false,selected.includes(t.id)));
      }
      offset=data.next_offset;
      more.hidden=offset==null;
    }finally{more.disabled=false;}
  };
  more.onclick=()=>safely(add);
  await add();
}
function timelineBox(selected,multiple,label='关联 Timeline'){
  return `<div data-timeline-picker>${field(label,`<select aria-label="${esc(label)}" name="timeline" ${multiple?'multiple size="4"':''}>${multiple?'':goalOption('','无')}
    ${selected.map(id=>goalOption(id,id,true)).join('')}</select>`)}<button type="button">加载更多 Timeline</button></div>`;
}
async function editGoal(isNew){
  const base=goalView?.goal;
  const goal=isNew?{}:base;
  const outlets=await loadNotificationChannels();
  const choices=(selected='')=>goalOption('','仅在平台提醒')+Object.entries(outlets.channels).map(([id,c])=>goalOption(id,c.label||id,id===selected)).join('');
  const memberRow=(name='',route='')=>`<div class="goal-member"><input aria-label="成员署名" name="member" value="${esc(name)}" placeholder="成员署名"><select aria-label="成员通知出口" name="route">${choices(route)}</select><button type="button" data-remove-member aria-label="移除成员">×</button></div>`;
  const inherited=Boolean(isNew?base:goal.parent_goal_id);
  const publicChoices=goalOption('',inherited?'沿用上级目标出口':'仅在平台提醒')+
    (inherited?goalOption('workspace','仅在平台提醒',goal.group_route==='workspace'):'')+
    Object.entries(outlets.channels).map(([id,c])=>goalOption(id,c.label||id,id===goal.group_route)).join('');
  const key=randomKey();
  const form=goalDialog(isNew?(base?'添加子目标':'新建协作目标'):'编辑目标',
    field('名称',input('title',goal.title,true))+field('目标',area('objective',goal.objective,true))+field('限制',area('constraints',goal.constraints))+
    timelineBox(goal.timeline_ids||[],true)+`<fieldset><legend>成员与个人通知出口</legend><div data-members>${(goal.members||[]).map(m=>memberRow(m.name,m.route)).join('')}</div><button data-add-member type="button">添加成员</button></fieldset>`+
    field('公开需求的通知出口',`<select name="group_route">${publicChoices}</select>`),
    async d=>{
      const members=[...form.querySelectorAll('.goal-member')].map(el=>({name:el.querySelector('input').value.trim(),route:el.querySelector('select').value})).filter(m=>m.name);
      const fields={title:d.get('title').trim(),objective:d.get('objective').trim(),constraints:d.get('constraints').trim(),timeline_ids:d.getAll('timeline'),group_route:d.get('group_route'),members};
      if(isNew){
        const r=await platformCall('create_work_goal',{...fields,key,...(base?{parent_goal_id:base.id}:{})});
        return {type:'goals',id:r.goal.id};
      }
      await platformCall('update_work_goal',{goal_id:goal.id,revision:goal.revision,change:fields});
    });
  form.querySelector('[data-add-member]').onclick=()=>form.querySelector('[data-members]').insertAdjacentHTML('beforeend',memberRow());
  form.addEventListener('click',e=>{if(e.target.closest('[data-remove-member]'))e.target.closest('.goal-member').remove();});
  await timelinePicker(form,goal.timeline_ids||[]);
}
function actorField(label,view=goalView){
  const saved=localStorage.getItem('goal-author')||'';
  return field(label,`<input name="actor" required value="${esc(saved)}" list="goal-names">`)+
    `<datalist id="goal-names">${goalMemberNames(view).map(n=>goalOption(n,n)).join('')}</datalist>`;
}
function rememberActor(data){
  const name=data.get('actor').trim();
  localStorage.setItem('goal-author',name);
  return name;
}
async function publishGoalResult(){
  const goal=goalView.goal,key=randomKey();
  const candidates=goalView.results.filter(r=>r.kind!=='progress');
  const form=goalDialog('发布成果或进展',actorField('署名')+
    field('类型','<select name="kind">'+Object.entries(goalKinds).map(([id,label])=>goalOption(id,label)).join('')+'</select>')+
    field('标题',input('title','',true))+field('结论或进展',area('summary','',true))+field('共享文件或链接（可选）',input('artifact'))+
    timelineBox([],false)+field('引用 Timeline 结果版本（可选）','<select name="record"><option value="">无</option></select>')+
    '<div data-custom-record hidden>'+field('结果 ID',input('record_id'))+field('结果版本','<input type="number" min="1" step="1" name="record_revision">')+'</div>'+
    (candidates.length?field('采用已有成果（可多选）','<select name="sources" multiple>'+goalResultOptions(candidates)+'</select>')+'<div data-source-preview></div>':''),
    async d=>{
      const a={goal_id:goal.id,key,kind:d.get('kind'),author:rememberActor(d),title:d.get('title').trim(),summary:d.get('summary').trim(),source_result_ids:d.getAll('sources')};
      if(d.get('artifact').trim())a.artifact=d.get('artifact').trim();
      if(d.get('timeline'))a.timeline_id=d.get('timeline');
      if(d.get('record')==='custom')a.record={timeline_id:a.timeline_id,id:d.get('record_id').trim(),revision:Number(d.get('record_revision'))};
      else if(d.get('record'))a.record={...JSON.parse(d.get('record')),timeline_id:a.timeline_id};
      await platformCall('publish_goal_result',a);
    },'发布');
  const sources=form.elements.sources;
  if(sources)sources.onchange=()=>{
    const index=goalEvidence(goalView);
    form.querySelector('[data-source-preview]').innerHTML=[...sources.selectedOptions].map(option=>{
      const r=index.byId.get(option.value);
      return `<article class="goal-row"><b>${esc(option.text)}</b><p>${esc(r.summary)}</p>${artifactHTML(r.artifact)}
        ${r.record?`<small>${esc(r.record.id)} · v${r.record.revision}</small>`:''}</article>`;
    }).join('');
  };
  const select=form.elements.record;
  select.onchange=()=>{
    const custom=select.value==='custom';
    form.querySelector('[data-custom-record]').hidden=!custom;
    form.elements.record_id.required=custom;
    form.elements.record_revision.required=custom;
  };
  form.elements.timeline.onchange=()=>safely(async()=>{
    const id=form.elements.timeline.value;
    select.innerHTML=goalOption('','无');
    select.onchange();
    if(!id)return;
    const data=await platformCall('read_work_timeline',{timeline_id:id,limit:1});
    if(!form.isConnected||form.elements.timeline.value!==id)return;
    for(const {id:record,revision} of data.results.records){
      select.add(new Option(`${record} · v${revision}`,JSON.stringify({id:record,revision})));
    }
    select.add(new Option('指定其他结果版本','custom'));
  });
  await timelinePicker(form,[]);
}
function showNeedForm(view,consumerId){
  const key=randomKey();
  const form=goalDialog(consumerId?'关联上游产物':'发布需求',actorField('发布人',view)+field(consumerId?'需要上游提供什么？':'需要什么？',area('text','',true))+
    (consumerId?'':'<label class="need-target-toggle"><input type="checkbox" name="linked"> 等待已知产物</label>')+
    '<fieldset data-target hidden disabled>'+timelineBox([],false,'产物所在的 Timeline')+
    field('产物','<select aria-label="产物" name="output" required></select>')+'</fieldset>',
    async d=>{
      const args={goal_id:view.goal.id,key,requester:rememberActor(d),text:d.get('text').trim()};
      if(consumerId)args.consumer_timeline_id=consumerId;
      if(consumerId||d.has('linked'))args.target={timeline_id:d.get('timeline'),...JSON.parse(d.get('output'))};
      await platformCall('open_goal_need',args);
    },consumerId?'关联':'发布');
  const fields=form.querySelector('[data-target]');
  const {timeline,output,linked}=form.elements;
  timeline.required=true;
  timeline.options[0].text='选择 Timeline';
  output.add(new Option('先选择产物所在的 Timeline',''));
  let loading;
  const toggle=()=>{
    const enabled=Boolean(consumerId||linked.checked);
    fields.hidden=fields.disabled=!enabled;
    if(enabled&&!loading){
      const linkedIds=view.goal.timeline_ids.filter(id=>id!==consumerId);
      loading=timelinePicker(form,linkedIds.length===1?linkedIds:[]).then(()=>{
        if(linkedIds.length===1&&!timeline.value)timeline.add(new Option(timelineOptionLabel(view.timelines.find(t=>t.id===linkedIds[0])),linkedIds[0],false,true));
        if(timeline.value)timeline.onchange();
      }).catch(error=>{loading=null;toast(error.message);});
    }
  };
  timeline.onchange=()=>safely(async()=>{
    const id=timeline.value;
    output.replaceChildren(new Option(id?'正在读取产物…':'先选择产物所在的 Timeline',''));
    if(!id)return;
    const {outputs}=await platformCall('list_timeline_outputs',{timeline_id:id});
    if(!form.isConnected||timeline.value!==id)return;
    const options=outputs.map(({id,revision,ready,node,port})=>new Option(
      `${node?node+' / '+port+' · ':''}${id} · v${revision}（${ready?'已回报':'待回报'}）`,JSON.stringify({id,revision})));
    output.replaceChildren(new Option(options.length?'选择产物':'此 Timeline 暂无已声明的产物',''),...options);
  });
  if(linked)linked.onchange=toggle;
  if(consumerId)toggle();
}
document.addEventListener('click',event=>{
  const btn=event.target.closest('[data-goal-action]');
  if(!btn)return;
  const action=btn.dataset.goalAction,id=btn.dataset.ident;
  safely(async()=>{
    if(action==='new'||action==='edit')return editGoal(action==='new');
    if(action==='publish')return publishGoalResult();
    if(action==='record'||action==='source'){
      const result=goalView.results.find(r=>r.id===id);
      if(action==='source'){
        const form=goalDialog('来源成果',resultHTML(result,goalView,true));
        form.addEventListener('click',e=>{
          if(e.target.closest('[data-route-link]')&&e.button===0&&!e.metaKey&&!e.ctrlKey&&!e.shiftKey)
            form.closest('dialog').close();
        });
        return;
      }
      const data=await platformCall('read_work_result',result.record);
      goalDialog(result.title,`<pre>${esc(JSON.stringify(data.record,null,2))}</pre>`);
      return;
    }
    if(action==='retry'){
      const n=goalView.notices.find(n=>n.id===id);
      if(n.status==='unknown'&&!confirm('上次送达情况未知。已核实未送达，重试发送？'))return;
      await platformCall('retry_goal_notice',{goal_id:goalView.goal.id,notice_id:id});
      await showGoals(activeRoute,true);
      return;
    }
    if(action==='need')return showNeedForm(goalView);

  });
});
