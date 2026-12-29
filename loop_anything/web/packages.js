'use strict';
// Packaging uses the same server codec as the CLI. Selecting a file never runs it.
$('catalog-page').querySelector('.toolbar').insertAdjacentHTML('beforeend','<button id="import-loop-package">导入 Loop 包</button>');
const packageDialog=document.createElement('dialog');packageDialog.id='package-dialog';packageDialog.className='editor-json-modal';
packageDialog.innerHTML=`<div class="dialog-heading"><h2>分享与安装 Loop</h2><button class="close-dialog" aria-label="关闭">×</button></div>
<p>同一种包支持未绑定、部分绑定和完整实现。安装不执行；smoke 只检查，不修复。请勿附带凭证、运行记录或私人数据。</p>
<section id="package-author"><h3>下载当前 Loop 源文件</h3><p class="small">包含 loop.json、流程图、Skill 与脚本。手动修改在导出的源文件中进行，重新打包后导入；已安装版本与已有运行保持原快照。</p><div id="package-asset-list"></div>
<button class="primary" id="package-export">下载 .loop.zip</button></section>
<hr><h3>导入已有包</h3><input type="file" id="package-upload" accept=".zip"><p id="package-summary" class="small">先选择包查看内容；不会自动安装或启动。</p>
<div class="dialog-tasks"><button id="package-edit" disabled>导入为草稿</button><button id="package-install" disabled>安装（不启动）</button></div>
<pre id="package-result" style="max-height:220px;overflow:auto;white-space:pre-wrap"></pre>`;
document.body.append(packageDialog);
let uploadedPackage=null;
function showPackage(authoring){
  if(authoring)editor.assets ||= [];
  $('package-author').hidden=!authoring;$('package-result').textContent='';
  if(authoring)renderPackageAssets();
  uploadedPackage=null;$('package-upload').value='';$('package-edit').disabled=$('package-install').disabled=true;
  $('package-summary').textContent='先选择包查看内容；不会自动安装或启动。';packageDialog.showModal();
}
function renderPackageAssets(){
  $('package-asset-list').innerHTML=(editor.assets||[]).map(a=>`<p>${esc(a.path)}</p>`).join('')||'<p class="muted small">未附带资源文件。</p>';
}
async function encodeFile(file){
  if(file.size>20*1024*1024)throw new Error('单个文件超过 20 MiB');
  const bytes=new Uint8Array(await file.arrayBuffer());let binary='';
  for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return btoa(binary);
}
function downloadPackage(encoded,name){
  const bytes=Uint8Array.from(atob(encoded),c=>c.charCodeAt(0));
  const url=URL.createObjectURL(new Blob([bytes],{type:'application/zip'}));
  const link=document.createElement('a');link.href=url;link.download=name+'.loop.zip';link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
$('package-upload').addEventListener('change',event=>safely(async()=>{
  uploadedPackage=null;$('package-edit').disabled=$('package-install').disabled=true;
  const file=event.target.files[0];if(!file)return;
  const encoded=await encodeFile(file);const inspected=await api('packages/inspect',{base64:encoded});
  uploadedPackage={encoded,...inspected};const missing=inspected.report.unbound_nodes;
  $('package-summary').textContent=`${inspected.document.loop_definition.name || inspected.document.loop_definition.id} · ${inspected.assets.length} 个资源文件 · 未绑定：${missing.length?missing.join('、'):'无'}。包有效，不代表环境已就绪。`;
  $('package-edit').disabled=$('package-install').disabled=false;
}));
document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button');if(!button)return;
  switch(button.id){
    case 'loop-package':showPackage(true);break;
    case 'import-loop-package':showPackage(false);break;
    case 'package-export':await withButtonBusy(button,async()=>{const result=editor.installedKey?await api('packages/export',await api('packages/read',{key:editor.installedKey})):await platformCall('manage_loop',{action:'export',draft_id:editor.id});downloadPackage(result.base64,editor.loop_definition.id);$('package-result').textContent='已导出，未启动任何任务。';});break;
    case 'package-edit':{
      if(!uploadedPackage)return;
      await withButtonBusy(button,async()=>{
        const imported=await api('packages/draft',{base64:uploadedPackage.encoded});
        rememberEditor();editor={...imported};
        packageDialog.close();openEditor();
      },{syncDisabled:()=>!uploadedPackage});break;}
    case 'package-install':{
      if(!uploadedPackage)return;
      await withButtonBusy(button,async()=>{
        const installed=await api('packages/install',{base64:uploadedPackage.encoded});
        await loadCatalog();packageDialog.close();await openLoop(installed.key);
        toast('已安装 Loop');
      },{syncDisabled:()=>!uploadedPackage});break;}
  }
}));

// Reuse draft assets and the revision-checked authoring tool; opening a file never executes it.
const schemeFileDialog=document.createElement('dialog');schemeFileDialog.className='scheme-file-dialog';document.body.append(schemeFileDialog);
document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('[data-open-scheme-asset]');if(!button||!editor)return;
  const draft=editor;
  const result=await platformCall('read_loop',{...readerIdentity(draft),asset_path:button.dataset.openSchemeAsset});
  if(editor!==draft||page!=='editor')return;
  const file=result.value;
  schemeFileDialog.innerHTML=`<div class="dialog-heading"><h2>${esc(file.path)}</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div><p class="small muted">包文件内容 · 只读；修改由 Agent 完成。</p><p class="small muted">${file.bytes} bytes · ${file.executable?'可执行':'普通文件'} · ${result.references.length} 处直接引用</p>${file.encoding==='utf-8'?`<textarea aria-label="包文件内容" spellcheck="false" readonly>${esc(file.content)}</textarea>`:'<p>二进制文件，可导出 Loop 包查看。</p>'}<details><summary>直接引用位置</summary><pre>${esc(pretty(result.references))}</pre></details><button type="button" class="close-dialog">关闭</button>`;
  schemeFileDialog.showModal();
}));

// Recipient settings stay outside the shared workflow. The web exposes reading/download;
// the existing Agent tools edit the JSON with a revision, without another configuration editor.
const loopConfigDialog=document.createElement('dialog');loopConfigDialog.className='editor-json-modal loop-config-modal';document.body.append(loopConfigDialog);
let viewedLoopConfig=null;
document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button');if(!button)return;
  if(button.dataset.loopConfig||button.id==='loop-config-template'){
    const draft=button.id==='loop-config-template'&&!editor.installedKey;
    const args=draft?{draft_id:editor.id}:{key:button.dataset.loopConfig||editor.installedKey};
    const result=await platformCall('loop_config',{action:'read_config',...args});
    viewedLoopConfig={text:result.raw??pretty(result.config),name:draft?'config.example.json':(button.dataset.loopConfig||editor.installedKey)+'.json'};
    loopConfigDialog.innerHTML=`<div class="dialog-heading"><h2>${draft?'分享用运行配置模板':'接收方运行配置'}</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div><p>${draft?'模板随 Loop 包分享；接收方填写自己的环境配置。':'新 Run 自动读取；本次启动参数优先。修改对应文件或通过 Agent 配置，已有 Run 保持原快照。'}</p><p class="small muted">${draft?'包内文件':'平台服务端文件'}：<code>${esc(result.path)}</code>${result.exists?'':'（尚未单独保存，当前显示模板）'}</p><textarea aria-label="运行配置 JSON" readonly>${esc(result.raw??pretty(result.config))}</textarea>${result.error?`<p class="task-error">${esc(result.error)}；可交给 Agent 修正后保存。</p>`:''}<div class="dialog-tasks"><button type="button" id="download-loop-config">下载配置文件</button><button type="button" class="close-dialog">关闭</button></div>`;
    loopConfigDialog.showModal();
  }
  if(button.id==='download-loop-config'&&viewedLoopConfig){
    const url=URL.createObjectURL(new Blob([viewedLoopConfig.text+'\n'],{type:'application/json'}));
    const a=document.createElement('a');a.href=url;a.download=viewedLoopConfig.name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  }
}));

// Mutable release aliases pointing to immutable installed Loop package keys.
const loopAliasDialog=document.createElement('dialog');
loopAliasDialog.id='loop-alias-dialog';
loopAliasDialog.className='editor-json-modal';
document.body.append(loopAliasDialog);
let activeAliasTargetKey='';

async function renderLoopAliasDialog(targetKey){
  activeAliasTargetKey=targetKey;
  const item=(typeof catalog!=='undefined'?catalog:[]).find(c=>c.key===targetKey);
  const bp=item?.loop_definition||{};
  const loopId=bp.id||'';
  const res=await platformCall('manage_loop',{action:'list_aliases',...(loopId?{loop_id:loopId}:{})});
  const aliases=res.aliases||[];
  const rowsHTML=aliases.length?aliases.map(a=>{
    const isCurrent=a.key===targetKey;
    const hist=Array.isArray(a.history)?a.history:[];
    const histHTML=hist.length?`<details style="margin-top:6px"><summary class="small muted">切换历史（${hist.length}）</summary><pre class="small" style="max-height:140px;overflow:auto">${esc(hist.slice().reverse().map(h=>`${h.from_key||'∅'} → ${h.to_key} (v${h.to_version||'?'})${h.note?' · '+h.note:''}`).join('\n'))}</pre></details>`:'';
    return `<div style="border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:8px">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <div><span class="badge completed">@${esc(a.alias)}</span> <strong>v${esc(a.version)}</strong> <code class="small muted">${esc(a.key.slice(0,20))}…</code>${isCurrent?' <span class="badge">当前版本</span>':''}</div>
        <div class="toolbar">
          ${!isCurrent&&!item?.archived_at?`<button type="button" data-alias-point="${esc(a.alias)}" data-alias-target="${esc(targetKey)}">指向此版本</button>`:''}
          ${a.previous_key?`<button type="button" data-alias-rollback="${esc(a.alias)}" data-alias-prev="${esc(a.previous_key)}">回滚上一版</button>`:''}
          <button type="button" data-alias-delete="${esc(a.alias)}">删除</button>
        </div>
      </div>
      ${a.note?`<p class="small muted" style="margin:6px 0 0">备注：${esc(a.note)}</p>`:''}
      ${a.previous_key?`<p class="small muted" style="margin:4px 0 0">上一版本：<code>${esc(a.previous_key)}</code></p>`:''}
      ${histHTML}
    </div>`;
  }).join(''):'<p class="small muted">当前 Loop 尚未配置发布别名。</p>';
  const addForm=item?.archived_at?'<p class="small muted">已归档版本不能作为别名目标。</p>':`
    <form id="loop-alias-form" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:12px">
      <input id="loop-alias-name" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}" placeholder="别名名称（如 stable / canary）" style="flex:1;min-width:160px">
      <input id="loop-alias-note" placeholder="切换备注（可选）" style="flex:1;min-width:160px">
      <button type="submit" class="primary">绑定到 v${esc(bp.version||'?')}</button>
    </form>`;
  loopAliasDialog.innerHTML=`<div class="dialog-heading"><h2>发布别名 · ${esc(bp.name||loopId||targetKey)}</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div>
    <p class="small muted">别名指向不可变版本快照（当前选中 <strong>v${esc(bp.version||'?')}</strong> · <code>${esc(targetKey)}</code>）。启动 Run 时按别名解析并锁定当时版本，后续切换或回滚不影响运行中的 Run。</p>
    <div>${rowsHTML}</div>
    ${addForm}
    <div class="dialog-tasks" style="margin-top:12px"><button type="button" class="close-dialog">关闭</button></div>`;
  if(!loopAliasDialog.open)loopAliasDialog.showModal();
}

document.addEventListener('click',event=>safely(async()=>{
  const button=event.target.closest('button');if(!button)return;
  const d=button.dataset;
  if(d.loopAliases){await renderLoopAliasDialog(d.loopAliases);return;}
  if(d.aliasPoint&&d.aliasTarget){
    await withButtonBusy(button,async()=>{
      await platformCall('manage_loop',{action:'set_alias',alias:d.aliasPoint,key:d.aliasTarget});
      await loadCatalog();await renderLoopAliasDialog(activeAliasTargetKey);
      toast(`已将 @${d.aliasPoint} 切换到当前版本`);
    });return;
  }
  if(d.aliasRollback&&d.aliasPrev){
    await withButtonBusy(button,async()=>{
      await platformCall('manage_loop',{action:'set_alias',alias:d.aliasRollback,key:d.aliasPrev,note:'Rollback to previous release'});
      await loadCatalog();await renderLoopAliasDialog(activeAliasTargetKey);
      toast(`已将 @${d.aliasRollback} 回滚到上一版本`);
    });return;
  }
  if(d.aliasDelete){
    await withButtonBusy(button,async()=>{
      await platformCall('manage_loop',{action:'delete_alias',alias:d.aliasDelete});
      await loadCatalog();await renderLoopAliasDialog(activeAliasTargetKey);
      toast(`已删除别名 @${d.aliasDelete}`);
    });return;
  }
}));

document.addEventListener('submit',event=>{
  if(event.target.id!=='loop-alias-form')return;
  event.preventDefault();
  const btn=event.target.querySelector('[type=submit]');
  safely(()=>withButtonBusy(btn,async()=>{
    const alias=$('loop-alias-name').value.trim();
    const note=$('loop-alias-note').value.trim();
    await platformCall('manage_loop',{action:'set_alias',alias,key:activeAliasTargetKey,...(note?{note}:{})});
    await loadCatalog();await renderLoopAliasDialog(activeAliasTargetKey);
    toast(`已绑定别名 @${alias}`);
  }));
});
