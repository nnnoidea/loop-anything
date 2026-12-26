'use strict';

const loopModelDialog=document.createElement('dialog');
loopModelDialog.className='loop-model-dialog';
loopModelDialog.setAttribute('aria-labelledby','loop-model-title');
document.body.append(loopModelDialog);

function agentModelModeLabel(mode){
  return {manual:'使用接手会话的模型',delegated:'由协作 Agent 决定',executor:'由执行命令决定'}[mode]||'';
}

function renderLoopModelSummary(item){
  $('open-loop-model-settings').hidden=!item.installedKey;
  $('reader-default-model').textContent=item.models?.default||(item.models?'自动选择':'');
}

function modelSettingsRow(id,node){
  const modes=[...new Set(Object.values(node.candidates))];
  const managed=modes.includes('managed');
  const suffix=modes.filter(mode=>mode!=='managed').map(agentModelModeLabel).join('、');
  return `<div class="loop-model-row" data-model-node="${esc(id)}">
    <div><strong>${esc(node.label)}</strong>${suffix?`<small>${esc(suffix)}</small>`:''}</div>
    ${managed?`<div class="loop-model-choice">
      <select aria-label="${esc(node.label)}模型来源">
        <option value="inherit">自动选择</option>
        <option value="override" ${node.override?'selected':''}>单独设置</option>
      </select>
      <input aria-label="${esc(node.label)}模型" list="loop-model-options" value="${esc(node.override||'')}" maxlength="100"
             spellcheck="false" ${node.override?'required':'hidden disabled'}>
    </div>`:''}
  </div>`;
}

async function openLoopModelSettings(focusNode){
  const item=editor;
  if(!item?.installedKey)return;
  const key=item.installedKey;
  const models=await platformCall('loop_config',{action:'read_models',key});
  if(editor!==item||page!=='editor'||loopModelDialog.open)return;
  const rows=Object.entries(models.nodes);
  const suggestions=[...new Set([models.fallback,models.default,...rows.map(([,node])=>node.override)].filter(Boolean))];
  const fallbackHint=models.fallback?`留空沿用启动命令，未指定时用 ${esc(models.fallback)}`:'留空沿用启动命令或 CLI 默认模型';
  loopModelDialog.innerHTML=`<div class="dialog-heading"><h2 id="loop-model-title">模型设置</h2>
    <button type="button" class="close-dialog" aria-label="关闭">×</button></div>
    <form class="loop-model-form">
      <datalist id="loop-model-options">${suggestions.map(model=>`<option value="${esc(model)}"></option>`).join('')}</datalist>
      <label class="loop-model-default">Loop 默认模型
        <input id="loop-default-model" list="loop-model-options" value="${esc(models.default||'')}" placeholder="${fallbackHint}" maxlength="100" spellcheck="false">
      </label>
      <p class="small muted">保存后用于新 Run 中由平台启动的受管 Agent CLI（Codex / Claude / Gemini 或配置了 model_flag 的自定义 CLI）。</p>
      ${rows.length?`<section class="loop-model-nodes"><h3>Agent 节点</h3>${rows.map(([id,node])=>modelSettingsRow(id,node)).join('')}</section>`:''}
      <p class="loop-model-error" role="alert" hidden></p>
      <div class="dialog-tasks"><button type="button" class="close-dialog">取消</button><button type="submit" class="primary">保存设置</button></div>
    </form>`;
  const form=loopModelDialog.querySelector('form');
  const defaultModel=$('loop-default-model');
  const settingsRows=[...form.querySelectorAll('[data-model-node]')];
  for(const row of settingsRows){
    const select=row.querySelector('select'),input=row.querySelector('input');
    if(!select)continue;
    select.addEventListener('change',()=>{
      const separate=select.value==='override';
      input.disabled=input.hidden=!separate;
      input.required=separate;
      if(separate){
        input.value ||= defaultModel.value || Object.values(models.nodes[row.dataset.modelNode].models)[0] || models.fallback || '';
        input.focus();
        input.select();
      }
    });
  }
  const submit=form.querySelector('[type=submit]'),error=form.querySelector('[role=alert]');
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    submit.disabled=true;
    error.hidden=true;
    try{
      const nodes={};
      for(const row of settingsRows){
        const select=row.querySelector('select');
        const id=row.dataset.modelNode;
        const value=select?select.value==='override'&&row.querySelector('input').value.trim():models.nodes[id].override;
        if(value)nodes[id]=value;
      }
      const saved=await platformCall('loop_config',{action:'set_models',key,revision:models.revision,models:{...(defaultModel.value.trim()?{default:defaultModel.value.trim()}:{}),nodes}});
      item.models=saved;
      loopModelDialog.close();
      if(editor===item&&page==='editor'){
        renderLoopModelSummary(item);
        renderAuthorProperties();
      }
      toast('模型设置已保存');
    }catch(failure){
      error.textContent=failure.message;
      error.hidden=false;
    }finally{
      submit.disabled=false;
    }
  });
  loopModelDialog.showModal();
  const target=settingsRows.find(row=>row.dataset.modelNode===focusNode)?.querySelector('select');
  (target||defaultModel).focus();
}

document.addEventListener('click',event=>{
  const button=event.target.closest('#open-loop-model-settings,[data-model-settings-node]');
  if(button)safely(()=>openLoopModelSettings(button.dataset.modelSettingsNode));
});
