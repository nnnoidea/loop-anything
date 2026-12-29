'use strict';
const settingsLabels={general:'常规与空间',executors:'执行端 (Executors)',notifications:'通知出口'};

async function readSpaces(){
  const spaceSettings=await api('spaces');
  $('space-current').textContent=spaceSettings.space==='team'?'团队平台':'本地平台';
  return spaceSettings.configuration;
}

function personalSettings(config){
  const root=$('settings-personal');
  if(!config){root.replaceChildren();return;}
  root.innerHTML=`<section class="settings-card"><h2 id="remote-address-label">团队中央服务器地址</h2>
    <form id="spaces-form">
    <div class="settings-input-row"><input id="space-team-url" aria-labelledby="remote-address-label" type="text" spellcheck="false" placeholder="https://team.example 或 nas:///挂载目录" value="${esc(config.team_url||'')}"><button class="primary">保存地址</button></div>
    <div id="space-web-field"><label for="space-team-web">团队网页地址（可选）</label><input id="space-team-web" placeholder="https://team.example" value="${esc(config.team_web_url||'')}"></div>
    <p class="settings-error" role="status"></p></form></section>
    <details class="settings-card settings-preference"><summary>默认空间偏好</summary>
    <form id="default-platform-form"><label for="space-default">新任务默认运行平台</label>
    <p class="small muted">供 Agent、命令行和下次启动时使用。</p>
    <div class="settings-input-row"><select id="space-default"><option value="auto">自动（优先团队）</option><option value="local">本地平台</option><option value="team">团队平台</option></select><button>保存偏好</button></div>
    <p class="settings-error" role="status"></p></form></details>`;
  const address=$('space-team-url'),web=$('space-team-web'),preference=$('space-default');
  preference.value=config.default_space;
  function showWebField(){$('space-web-field').hidden=!(address.value.trim().startsWith('nas:')||web.value);}
  showWebField();address.oninput=showWebField;

  async function save(event,change,message){
    event.preventDefault();
    const form=event.currentTarget,button=form.querySelector('button'),error=form.querySelector('[role=status]');
    button.disabled=true;error.textContent='';
    try{
      const result=await api('spaces',{revision:config.revision,change});
      Object.assign(config,result.configuration);
      if('default_space' in change)preference.value=config.default_space;
      toast(message);
    }catch(e){error.textContent=e.message;}
    finally{button.disabled=false;}
  }
  $('spaces-form').onsubmit=event=>{
    const team=address.value.trim()||null;
    const change={team_url:team};
    if(!team && config.default_space==='team')change.default_space='auto';
    if(!team || !$('space-web-field').hidden)change.team_web_url=team?(web.value.trim()||null):null;
    save(event,change,team?'团队服务器地址已保存':'远端服务器地址已清除').then(()=>{
      if(!team && !config.team_url){web.value='';showWebField();}
    });
  };
  $('default-platform-form').onsubmit=event=>save(event,{default_space:preference.value},'默认空间偏好已保存');
}

function renderExecutorsSettings(list){
  if(!list.length){
    return `<section class="settings-card">
      <h2>已注册的接单执行端 (Executors)</h2>
      <p class="small muted">团队成员在自己开发机或集群节点运行 <code>loop-anything client local</code> 即可按需接单执行 Agent 或业务脚本，无需把业务数据或密钥放到中央机。</p>
      <p class="empty-inline">当前还没有在线或已注册的执行端。</p>
    </section>`;
  }
  return `<section class="settings-card">
    <h2>已注册的接单执行端 (Executors)</h2>
    <p class="small muted">通过 <code>start_run(agent_executor=&lt;id&gt;)</code> 将未绑定 Agent 节点路由到个人机，同时保持数据与脚本留在中央/集群。</p>
    <div class="metric-matrix"><table><thead><tr><th>ID / 名称</th><th>状态</th><th>负责人 / 主机</th><th>可接类型</th><th>并发容量</th></tr></thead><tbody>
      ${list.map(ex=>`<tr>
        <td><strong>${esc(ex.name||ex.id)}</strong><br><small class="muted"><code>${esc(ex.id)}</code></small></td>
        <td>${badge(ex.online?'running':'paused')} <small>${ex.online?'在线':'离线'}</small></td>
        <td>${esc([ex.owner,ex.machine].filter(Boolean).join(' · ')||'—')}</td>
        <td>${(ex.accept_kinds||['agent','command','external']).map(k=>`<span class="tag-chip tag-chip-sm">${esc(k)}</span>`).join(' ')}</td>
        <td>${esc(ex.active||0)} / ${esc(ex.capacity||1)}</td>
      </tr>`).join('')}
    </tbody></table></div>
  </section>`;
}

function renderNotificationsSettings(outlets){
  const list=unifiedNotificationOutlets(outlets).filter(o=>o.id!=='workspace');
  return `<section class="settings-card">
    <div class="settings-row">
      <div><h2>通用通知出口（Webhook / 命令适配器）</h2><p class="small muted">支持任意 HTTP JSON Webhook 或自定义命令脚本（标准输入 JSON → 标准输出 <code>{"delivered": true}</code>；随仓 <code>contrib/transports/</code> 提供 Slack / 飞书示例脚本）。</p></div>
      <button type="button" class="primary" id="notification-outlets">配置通知出口</button>
    </div>
    ${list.length?`<div class="metric-matrix" style="margin-top:12px"><table><thead><tr><th>名称 / ID</th><th>类型</th><th>负责人默认</th><th>目标</th></tr></thead><tbody>
      ${list.map(o=>`<tr><td><strong>${esc(o.label)}</strong><br><small class="muted"><code>${esc(o.id)}</code></small></td><td><span class="tag-chip tag-chip-sm">${esc(o.kind||'webhook')}${o.is_group?' · 群':''}</span></td><td>${esc(o.owner||'—')}</td><td><code class="small">${esc(o.destination||'—')}</code></td></tr>`).join('')}
    </tbody></table></div>`:'<p class="empty-inline">当前仅使用平台站内通知区；点击右上角可添加 Webhook 或自定义适配器。</p>'}
  </section>`;
}

async function renderSettings(tab){
  const route=activeRoute,content=$('settings-content'),body=$('settings-body');
  document.querySelectorAll('[data-settings-tab]').forEach(el=>{
    const current=el.dataset.settingsTab===tab;
    el.classList.toggle('active',current);
    if(current)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
  });
  const loadToken=typeof beginLoading==='function'?beginLoading(body):0;
  try{
    if(tab==='general'){
      const config=await readSpaces();
      if(activeRoute===route){
        $('settings-general').hidden=false;
        content.replaceChildren();
        personalSettings(config);
      }
    }else if(tab==='executors'){
      const data=await api('executors');
      if(activeRoute===route){
        $('settings-general').hidden=true;
        content.innerHTML=renderExecutorsSettings(data.executors||[]);
      }
    }else if(tab==='notifications'){
      const outlets=await loadNotificationChannels();
      if(activeRoute===route){
        $('settings-general').hidden=true;
        content.innerHTML=renderNotificationsSettings(outlets);
      }
    }
  }catch(error){
    if(activeRoute===route){
      $('settings-general').hidden=tab!=='general';
      content.innerHTML=`<p class="notice" role="alert">读取设置失败 · ${esc(error.message)}</p>`;
    }
  }finally{
    if(loadToken&&typeof endLoading==='function')endLoading(body,loadToken);
  }
}
window.addEventListener('DOMContentLoaded',()=>safely(readSpaces));
