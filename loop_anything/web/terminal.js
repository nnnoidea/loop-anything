'use strict';
// The panel attaches to an existing execution; opening/closing it never starts/stops work.
const terminalDialog=document.createElement('dialog');terminalDialog.id='terminal-dialog';
terminalDialog.innerHTML='<div class="dialog-heading"><h2 id="terminal-title">执行终端</h2><button id="terminal-close" aria-label="关闭终端">×</button></div><div class="terminal-toolbar"><label>执行会话<select id="terminal-session"></select></label><span id="terminal-status" role="status"></span><button id="terminal-recover" hidden>已确认旧进程停止</button><button id="terminal-interrupt" disabled>发送 Ctrl+C</button></div><p id="terminal-help" class="small muted">关闭面板后任务继续运行。任务结果以平台提交记录为准。</p><div id="terminal-screen"></div><p id="terminal-error" role="alert"></p>';
document.body.append(terminalDialog);
let terminalView=null,terminalOpenToken=0,xtermLoadPromise=null;
const terminalAssetVersion=(()=>{
  if(typeof document==='undefined')return '';
  const src=document.currentScript?.getAttribute?.('src')
    ||document.querySelector?.('script[src*="/terminal.js"]')?.getAttribute?.('src')
    ||document.querySelector?.('script[src*="/app.js"]')?.getAttribute?.('src')||'';
  const idx=src.indexOf('?');
  return idx>=0?src.slice(idx):'';
})();
function ensureTerminalStylesheet(href){
  if(typeof document==='undefined'||!document.head)return;
  const escAttr=typeof CSS!=='undefined'&&CSS.escape?CSS.escape(href):href.replace(/"/g,'\\"');
  if(document.querySelector(`link[data-lazy-href="${escAttr}"]`))return;
  const link=document.createElement('link');
  link.rel='stylesheet';link.href=href;link.dataset.lazyHref=href;
  document.head.append(link);
}
function loadTerminalScript(src){
  return new Promise((resolve,reject)=>{
    if(typeof document==='undefined'||!document.head){reject(new Error('无法加载终端组件'));return;}
    const escAttr=typeof CSS!=='undefined'&&CSS.escape?CSS.escape(src):src.replace(/"/g,'\\"');
    const existing=document.querySelector(`script[data-lazy-src="${escAttr}"]`);
    if(existing&&existing.dataset.loaded==='true'){resolve();return;}
    if(existing)existing.remove();
    const script=document.createElement('script');
    script.src=src;script.async=false;script.dataset.lazySrc=src;
    script.onload=()=>{script.dataset.loaded='true';resolve();};
    script.onerror=()=>{script.remove();reject(new Error('无法加载终端组件：'+src));};
    document.head.append(script);
  });
}
function ensureXtermLoaded(){
  if(typeof Terminal==='function'&&typeof FitAddon!=='undefined'&&typeof FitAddon?.FitAddon==='function'){
    return Promise.resolve();
  }
  if(xtermLoadPromise)return xtermLoadPromise;
  const v=terminalAssetVersion;
  ensureTerminalStylesheet('/xterm.css'+v);
  xtermLoadPromise=(async()=>{
    await loadTerminalScript('/xterm.js'+v);
    await loadTerminalScript('/xterm-fit.js'+v);
    if(typeof Terminal!=='function'||typeof FitAddon==='undefined'||typeof FitAddon?.FitAddon!=='function'){
      throw new Error('终端组件初始化失败');
    }
  })().catch(error=>{
    xtermLoadPromise=null;
    throw error;
  });
  return xtermLoadPromise;
}
function closeTerminal(){terminalOpenToken++;const view=terminalView;terminalView=null;if(view){clearTimeout(view.timer);view.observer.disconnect();view.term.dispose();}terminalDialog.close();}
$('terminal-close').onclick=closeTerminal;terminalDialog.addEventListener('cancel',event=>{event.preventDefault();closeTerminal();});
function terminalSend(view,body){
  if(terminalView!==view||!view.canInput)return;
  const session=view.session;
  view.writes=view.writes.then(()=>{
    if(terminalView!==view||view.session!==session||!view.canInput)return;
    return api(view.url,{session_id:session,...body});
  }).catch(error=>{if(terminalView===view){view.canInput=false;view.term.options.disableStdin=true;$('terminal-error').textContent=error.message;}});
}
function resolveTerminalRun(runId){
  if(runId&&typeof run!=='undefined'&&run?.id===runId)return run;
  if(runId&&typeof currentTimelineTopicData!=='undefined'&&currentTimelineTopicData?.workspace_run?.id===runId){
    return currentTimelineTopicData.workspace_run;
  }
  if(!runId&&typeof run!=='undefined'&&run)return run;
  if(!runId&&typeof currentTimelineTopicData!=='undefined'&&currentTimelineTopicData?.workspace_run){
    return currentTimelineTopicData.workspace_run;
  }
  return null;
}
async function openTerminal(executionId,sessionId=null,runId=null){
  closeTerminal();
  const targetRun=resolveTerminalRun(runId);
  const resolvedRunId=runId||targetRun?.id||'';
  if(!resolvedRunId)return;
  const attempt=targetRun?.executions?.find(e=>e.id===executionId)||null;
  const titleNode=attempt?(attemptNode(attempt,targetRun)?.label||targetRun?.loop_definition?.nodes?.[attempt.node]?.label||attempt.node):executionId;
  $('terminal-title').textContent=attempt?`${titleNode} · 第 ${attempt.attempt} 次执行`:`执行终端 · ${executionId}`;
  $('terminal-status').textContent='连接中…';$('terminal-error').textContent='';$('terminal-screen').replaceChildren();$('terminal-session').replaceChildren();$('terminal-interrupt').disabled=true;$('terminal-recover').hidden=true;
  terminalDialog.showModal();
  const openToken=++terminalOpenToken;
  if(typeof Terminal!=='function'||typeof FitAddon==='undefined'||typeof FitAddon?.FitAddon!=='function'){
    $('terminal-status').textContent='正在加载终端组件…';
    try{await ensureXtermLoaded();}
    catch(error){
      if(openToken===terminalOpenToken&&terminalDialog.open){
        $('terminal-status').textContent='加载失败';
        $('terminal-error').textContent=error.message||'终端组件加载失败，请重试';
      }
      return;
    }
    if(openToken!==terminalOpenToken||!terminalDialog.open)return;
    $('terminal-status').textContent='连接中…';
  }
  const term=new Terminal({convertEol:!(attempt?.implementation?.terminal),disableStdin:true,cursorBlink:true,fontSize:13,scrollback:10000,theme:{background:'#151923',foreground:'#e4e8ef'},linkHandler:{activate:()=>{}}});
  for(const prefix of ['', '?', '>'])for(const final of ['n','c'])term.parser.registerCsiHandler({prefix,final},()=>true);
  const fit=new FitAddon.FitAddon();term.loadAddon(fit);term.open($('terminal-screen'));fit.fit();
  const view={term,fit,url:`runs/${encodeURIComponent(resolvedRunId)}/executions/${encodeURIComponent(executionId)}/terminal`,session:sessionId,cursor:0,writes:Promise.resolve(),canInput:false,timer:null,executionId,runId:resolvedRunId};terminalView=view;
  view.observer=new ResizeObserver(()=>{if(terminalView===view){fit.fit();terminalSend(view,{cols:term.cols,rows:term.rows});}});view.observer.observe($('terminal-screen'));
  term.onData(data=>{if(view.canInput)for(let i=0;i<data.length;i+=4000)terminalSend(view,{data:data.slice(i,i+4000)});});
  async function poll(){
    try{
      const result=await api(view.url+`?after=${view.cursor}`+(view.session?'&session='+encodeURIComponent(view.session):''));
      if(terminalView!==view)return;
      const session=result.session;if(session)term.options.convertEol=!session.interactive;
      if(!session){$('terminal-status').textContent='暂无会话记录';$('terminal-help').textContent='尚未启动命令，或此执行发生在终端记录功能启用前。';}
      else{
        view.session=session.id;
        const select=$('terminal-session');if(select.options.length!==result.sessions.length){select.replaceChildren(...result.sessions.map((s,i)=>new Option(`${i+1} · ${new Date(s.created_at*1000).toLocaleTimeString()}`,s.id)));select.value=session.id;}
        if(result.output.length)await new Promise(resolve=>term.write(result.output.map(row=>row.text).join(''),resolve));
        if(terminalView!==view)return;
        const becameInteractive=!view.canInput&&session.can_input;view.cursor=result.cursor;view.canInput=!!session.can_input;term.options.disableStdin=!view.canInput;$('terminal-interrupt').disabled=!view.canInput;
        $('terminal-status').textContent=({starting:'正在启动',running:'运行中',exited:'进程已退出',error:'执行异常',interrupted:'连接已中断',released:'已确认停止'})[session.state]||session.state;
        if(session.returncode!==undefined)$('terminal-status').textContent+=' · 退出码 '+session.returncode;
        $('terminal-help').textContent=session.output_source==='native_session'?'执行过程保存在原 Agent session；可复制本地恢复命令或交接指令继续。':view.canInput?'点击终端即可输入；关闭面板后任务继续运行。Agent 调用 finish 后平台关闭本次会话。':session.interactive?'执行结束后可查看历史；继续工作请从任务操作发起。':'实时显示命令输出；此命令使用一次性输入，不接受终端交互。';
        $('terminal-error').textContent=session.error||session.native_session_error||view.notice||'';
        $('terminal-recover').hidden=session.state!=='interrupted';
        if(becameInteractive){terminalSend(view,{cols:term.cols,rows:term.rows});term.focus();}
      }
      view.timer=setTimeout(poll,result.more?0:350);
    }catch(error){if(terminalView===view){view.canInput=false;term.options.disableStdin=true;$('terminal-error').textContent=error.message;view.timer=setTimeout(poll,1500);}}
  }
  poll();
}
$('terminal-session').onchange=()=>{if(terminalView)openTerminal(terminalView.executionId,$('terminal-session').value,terminalView.runId);};
$('terminal-recover').onclick=()=>safely(async()=>{const view=terminalView;if(!view)return;await api(view.url,{action:'confirm_stopped',session_id:view.session,confirmed_stopped:true});$('terminal-recover').hidden=true;toast('已记录进程停止，可以重新恢复会话');});
$('terminal-interrupt').onclick=()=>{if(terminalView)terminalSend(terminalView,{data:'\x03'});};
document.addEventListener('click',event=>{const button=event.target.closest('[data-open-terminal]');if(button)safely(()=>openTerminal(button.dataset.openTerminal,null,button.dataset.openTerminalRun||null));});

const resumeDialog=document.createElement('dialog');resumeDialog.id='resume-agent-dialog';resumeDialog.className='external-connect-dialog';
resumeDialog.innerHTML=`<div class="dialog-heading"><h2>接续 / 恢复 Agent 会话</h2><button type="button" id="resume-agent-close" aria-label="关闭恢复会话">×</button></div>
  <p id="resume-agent-notice" class="small muted"></p>
  <div id="resume-shell-block" hidden>
    <label for="resume-shell-cmd">本地 CLI 恢复命令（推荐在原执行机粘贴运行）</label>
    <pre id="resume-shell-cmd" class="external-connect-pre"></pre>
    <div class="toolbar" style="margin-bottom:12px"><button type="button" class="primary" id="resume-copy-shell">一键复制本地恢复命令</button></div>
  </div>
  <div>
    <label for="resume-handoff-prompt">交接给任意本地 Agent（Claude Code / Codex / Gemini / Cursor）</label>
    <textarea id="resume-handoff-prompt" class="handoff-prompt-textarea" rows="6" readonly></textarea>
    <div class="toolbar" style="margin:8px 0 12px"><button type="button" class="primary" id="resume-copy-handoff">复制交接指令给 Agent</button></div>
  </div>
  <details id="resume-pty-section"><summary>高级：由服务端发起交互式 PTY 接管（仅 macOS / Linux）</summary>
    <form id="resume-agent-form" style="margin-top:10px">
      <div class="candidate-identity"><label>CLI<select id="resume-agent-provider"><option value="codex">Codex</option><option value="claude">Claude Code</option><option value="gemini">Gemini CLI</option><option value="custom">其他 CLI</option></select></label><label>原生 session ID<input id="resume-agent-id" required placeholder="该次 CLI 执行的真实会话 ID"></label></div>
      <label>工作目录<input id="resume-agent-cwd" placeholder="沿用原执行目录"></label>
      <p id="resume-agent-identity-note" class="small muted"></p>
      <label>想继续讨论或处理什么？<textarea id="resume-agent-message" rows="3" required placeholder="例如：解释这次结果，并指出还有哪些未验证的假设"></textarea></label>
      <details><summary>恢复命令（每行一个参数，或 JSON 数组）</summary><textarea id="resume-agent-command" class="code" rows="4" required></textarea><p class="small muted">使用 {{session_id}} 和 {{prompt}} / {{prompt_file}}。</p></details>
      <p id="resume-agent-error" role="alert"></p>
      <div class="dialog-tasks"><button class="primary" id="resume-agent-submit">由服务端恢复并继续</button></div>
    </form>
  </details>`;
document.body.append(resumeDialog);
let resumeTarget=null;
$('resume-agent-close').onclick=()=>resumeDialog.close();
$('resume-copy-shell').onclick=()=>safely(async()=>{
  const ok=typeof copyTextReliable==='function'?await copyTextReliable($('resume-shell-cmd').textContent):false;
  toast(ok?'本地恢复命令已复制':'请手动选中命令复制');
});
$('resume-copy-handoff').onclick=()=>safely(async()=>{
  const ok=typeof copyTextReliable==='function'?await copyTextReliable($('resume-handoff-prompt').value):false;
  toast(ok?'Agent 交接指令已复制':'请手动选中指令复制');
});
async function openAgentSession(executionId,explicitRunId=null){
  const targetRun=resolveTerminalRun(explicitRunId);
  const runId=explicitRunId||targetRun?.id||'';
  if(!runId)throw new Error('找不到对应的 Run 上下文');
  const info=await api(`runs/${encodeURIComponent(runId)}/executions/${encodeURIComponent(executionId)}/session`);
  if(info.active_session){await openTerminal(executionId,info.active_session,runId);return;}
  resumeTarget={runId,executionId,revision:info.revision,native:info.native_session};
  $('resume-agent-notice').textContent=info.notice||'';
  $('resume-shell-block').hidden=!info.shell_command;
  $('resume-shell-cmd').textContent=info.shell_command||'';
  $('resume-handoff-prompt').value=info.handoff_prompt||'';
  $('resume-pty-section').open=false;
  $('resume-agent-cwd').value=info.cwd||'';
  $('resume-agent-provider').value=info.provider||'custom';
  $('resume-agent-id').value=info.native_session?.id||'';
  $('resume-agent-command').value=argvText(info.resume_command||[]);
  $('resume-agent-message').value='';
  $('resume-agent-error').textContent='';
  $('resume-agent-identity-note').textContent=info.native_session?'已关联该次执行的原生 CLI 会话。':'该次执行尚未记录原生 session ID，可直接复制上方交接指令交给本机 Agent。';
  $('resume-agent-submit').disabled=!info.can_resume;
  if(!info.can_resume)$('resume-agent-error').textContent='当前主机或 Run 状态不支持服务端 PTY 接管，请使用上方「复制本地恢复命令 / 交接指令」。';
  resumeDialog.showModal();
}
$('resume-agent-provider').onchange=()=>{
  const provider=$('resume-agent-provider').value;
  $('resume-agent-command').value=(provider==='codex'?['codex','resume','{{session_id}}','{{prompt}}']:provider==='claude'?['claude','--resume','{{session_id}}','{{prompt}}']:provider==='gemini'?['gemini','--resume','{{session_id}}','{{prompt}}']:[]).join('\n');
};
$('resume-agent-form').onsubmit=async event=>{
  event.preventDefault();$('resume-agent-submit').disabled=true;
  try{const value=await api(`runs/${encodeURIComponent(resumeTarget.runId)}/executions/${encodeURIComponent(resumeTarget.executionId)}/resume`,{revision:resumeTarget.revision,previous_native_session:resumeTarget.native,provider:$('resume-agent-provider').value,native_session_id:$('resume-agent-id').value.trim(),command:readArgv($('resume-agent-command').value),message:$('resume-agent-message').value,...($('resume-agent-cwd').value.trim()?{cwd:$('resume-agent-cwd').value.trim()}:{})});resumeDialog.close();await openTerminal(resumeTarget.executionId,value.session_id,resumeTarget.runId);if(value.attached&&terminalView){terminalView.notice='此会话已在运行，本次要求尚未发送。请在终端输入：'+$('resume-agent-message').value;$('terminal-error').textContent=terminalView.notice;}}
  catch(error){$('resume-agent-error').textContent=error.message;const current=await api(runWorkspacePath(resumeTarget.runId));resumeTarget.revision=current.revision;}
  finally{$('resume-agent-submit').disabled=false;}
};
document.addEventListener('click',event=>{const button=event.target.closest('button');if(!button)return;const d=button.dataset;
  if(d.agentSession)safely(()=>openAgentSession(d.agentSession,d.agentSessionRun||null));
});
