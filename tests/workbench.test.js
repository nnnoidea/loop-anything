'use strict';
const {test}=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const source=fs.readFileSync('loop_anything/web/work.js','utf8');
function context(extra={}){
  const fields=new Map();
  const field=id=>{if(!fields.has(id))fields.set(id,{innerHTML:'',textContent:'',hidden:false,querySelectorAll(){return [];},insertAdjacentHTML(_,value){this.innerHTML+=value;},remove(){fields.delete(id);}});return fields.get(id);};
  const ctx=vm.createContext({document:{addEventListener(){}},$:field,page:'timelines',activeRoute:{type:'timelines'},
    esc:v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
    runDate:v=>String(v),
    routeHash:r=>{
      if(r.type==='compare'&&r.tag)return '#work/compare?tag='+encodeURIComponent(r.tag);
      if(r.type==='timeline')return '#timeline/'+encodeURIComponent(r.id||'')+(r.focus?'?focus='+encodeURIComponent(r.focus):'');
      return '#'+r.type+'/'+encodeURIComponent(r.id||'');
    },
    badge:s=>`<span>${s}</span>`,readerJSON:()=>'',...extra});
  vm.runInContext(source,ctx);return {ctx,field};
}

test('Timeline groups show Loop counts and temporary work without eagerly rendering cards',async()=>{
  const {ctx,field}=context({platformCall:async()=>({groups:[{loop_id:'research',name:'<Research>',count:28},{loop_id:null,name:'临时工作',count:3}],timelines:[]})});
  await vm.runInContext('showWorkLibrary()',ctx);
  assert.match(field('timelines-list').innerHTML,/28 条 Timeline/);
  assert.match(field('timelines-list').innerHTML,/临时工作/);
  assert.match(field('timelines-list').innerHTML,/&lt;Research>/);
  assert.doesNotMatch(field('timelines-list').innerHTML,/class="timeline-card"/);
  ctx.platformCall=async()=>({groups:[],timelines:[]});await vm.runInContext('showWorkLibrary()',ctx);
  assert.match(field('timelines-list').innerHTML,/从一件想做的事开始/);
});

test('expanded group requests only its page and keeps escaped Timeline links',async()=>{
  const calls=[],body={innerHTML:''};
  const element={dataset:{timelineGroup:'null'},isConnected:true,querySelector:()=>body};
  const {ctx}=context({element,platformCall:async(name,args)=>{calls.push(args);return {total:25,timelines:[{id:'t1',title:'<script>unsafe</script>',objective:'Goal',created_at:1}],next_offset:24};}});
  await vm.runInContext('loadTimelineGroup(element,12)',ctx);
  assert.equal(calls[0].unbound,true);assert.equal(calls[0].offset,12);assert.equal(calls[0].limit,12);
  assert.equal(calls[0].loop_id,undefined);
  assert.match(body.innerHTML,/href="#timeline\/t1" data-route-link/);
  assert.match(body.innerHTML,/&lt;script>/);assert.doesNotMatch(body.innerHTML,/<script>/);
  assert.match(body.innerHTML,/data-timeline-page="24"/);
  element.dataset.timelineGroup='"research"';await vm.runInContext('loadTimelineGroup(element,0)',ctx);
  assert.equal(calls[1].loop_id,'research');assert.equal(calls[1].unbound,undefined);
});

test('late Timeline read cannot replace a newer page',async()=>{
  let resolve;const {ctx,field}=context({platformCall:()=>new Promise(r=>resolve=r)});
  const reading=vm.runInContext('showWorkLibrary()',ctx);
  ctx.page='monitors';field('timelines-list').innerHTML='new page';resolve({timelines:[]});await reading;
  assert.equal(field('timelines-list').innerHTML,'new page');
});

test('Timeline detail links to the existing Run, retains platform diagnostics in work-trail, and hides misleading disabled Run shell when no Run exists',async()=>{
  const {ctx,field}=context({
    page:'timeline',
    activeRoute:{type:'timeline',id:'t1'},
    platformCall:async()=>({
      timeline:{title:'Work',objective:'Goal',constraints:'Limits'},
      runs:[{id:'run1',title:'Result',status:'paused'}],
      entries:[
        {at:2,kind:'progress',text:'My <progress>'},
        {at:1,kind:'alert',actor:'platform',text:'[FileNotFoundError] Missing base weights'},
      ],
      has_more:true,
      cursor:100
    })
  });
  await vm.runInContext("showWorkTimeline('t1')",ctx);
  assert.match(field('timeline-mode-switch').innerHTML,/进展与结论/);
  assert.match(field('timeline-mode-switch').innerHTML,/执行过程 \(Run\)/);
  assert.match(field('timeline-content').innerHTML,/href="#run\/run1" data-route-link/);
  assert.match(field('timeline-content').innerHTML,/My &lt;progress>/);
  // Platform diagnostic entries are NO LONGER filtered out from work-trail!
  assert.match(field('timeline-content').innerHTML,/\[FileNotFoundError\] Missing base weights/);
  assert.match(field('work-entries').innerHTML,/data-after="100"/);

  // Companion-backed Timeline without native Runs hides misleading disabled tab & strips raw companion_status KV echo
  const compTl=context({
    page:'timeline',
    activeRoute:{type:'timeline',id:'t-comp'},
    platformCall:async()=>({
      timeline:{id:'t-comp',title:'External SFT',companion_id:'comp-1',objective:'Distill 1M'},
      runs:[],
      progress:{at:5,kind:'state',text:'mode · training_dir · overall_status · failed · headline · 缺权重已停摆 6h · path · /mnt/shared/exp'},
      business_state:{total:1,complete:true,records:[{type:'companion_status',id:'latest',revision:1,summary:{mode:'training_dir',headline:'缺权重已停摆 6h',path:'/mnt/shared/exp'}}]},
      entries:[],
      has_more:false,
    })
  });
  await vm.runInContext("showWorkTimeline('t-comp')",compTl.ctx);
  assert.equal(compTl.field('timeline-mode-switch').hidden,true);
  assert.doesNotMatch(compTl.field('timeline-mode-switch').innerHTML,/尚未启动 Run/);
  assert.doesNotMatch(compTl.field('timeline-content').innerHTML,/本平台暂无关联 Run|mode · training_dir/);
});

test('Task list cards render lightweight source badges, sanitize bare machine KV dictionaries, and flag bare-running unsubscribed topics',()=>{
  const {ctx}=context();
  const html=ctx.timelineCards([
    {
      id:'tl-comp-1',
      title:'Teacher Triple Inference',
      companion_id:'comp-triple',
      owner:'alice',
      overall_status:'running',
      subscribed:false,
      progress:{at:10,text:'mode · batch_shards · overall_status · running · headline · 17/33 分片推进中 · path · /mnt/shared/triple'},
      tags:['distill'],
    },
    {
      id:'tl-run-1',
      title:'Managed Ranking Loop',
      loop_name:'自动研究',
      active_run_id:'run-9',
      active_run:{id:'run-9',title:'Round 3',status:'running'},
      subscribed:true,
      subscription_label:'👤 alice 飞书私聊',
      progress:{at:12,text:'🏆 当前最优 F1 0.842 (+2.8%)'},
      tags:[],
    }
  ]);
  assert.match(html,/外部目录 · 只读/);
  assert.match(html,/托管 Loop/);
  assert.doesNotMatch(html,/mode · batch_shards/);
  assert.match(html,/17\/33 分片推进中/);
  assert.match(html,/🔕 无飞书告警/);
  assert.match(html,/🔔 👤 alice 飞书私聊/);
});

test('Timeline file preview escapes content and import retries keep the same request',async()=>{
  const calls=[],routes=[],document={format:'loop-anything-timeline',timeline:{title:'<Imported>',objective:'Continue research'},state:[],results:[],entries:[]};
  const file=new Blob([JSON.stringify(document).replace('"results":[]','"results":[{"value":9007199254740993}]')]);
  const {ctx,field}=context({randomKey:()=> 'same-request',file,
    navigateTo:async r=>routes.push(r),toast:()=>{},fetch:async(url,options)=>{calls.push(options);if(calls.length===1)throw new Error('temporary failure');return {ok:true,json:async()=>({timeline_id:'local-copy'})};}});
  field('timeline-import-dialog').close=()=>{};
  await vm.runInContext('selectTimelineFile(file)',ctx);
  assert.match(field('timeline-import-preview').innerHTML,/&lt;Imported>/);
  assert.equal(field('timeline-import-confirm').disabled,false);
  await vm.runInContext('importSelectedTimeline()',ctx);
  assert.equal(field('timeline-import-error').hidden,false);
  await vm.runInContext('importSelectedTimeline()',ctx);
  assert.equal(calls[0].headers['X-Request-Id'],calls[1].headers['X-Request-Id']);
  assert.equal(calls[1].body,file);
  assert.match(await calls[1].body.text(),/9007199254740993/);
  assert.equal(routes[0].id,'local-copy');
});

test('Timeline download preserves server bytes',async()=>{
  const payload=new Blob(['{"value":9007199254740993}']);
  let downloaded;
  const {ctx}=context({activeRoute:{id:'t1'},fetch:async()=>({ok:true,blob:async()=>payload}),
    URL:{createObjectURL(blob){downloaded=blob;return 'blob:test';}},toast(){},setTimeout(){}});
  ctx.document.createElement=()=>({click(){}});
  await vm.runInContext('downloadTimeline({})',ctx);
  assert.equal(downloaded,payload);
});

test('invalid files do not enable import; delayed file reads cannot overwrite a newer choice',async()=>{
  let resolve;const {ctx,field}=context({randomKey:()=> 'key',oldFile:{size:10,text:()=>new Promise(r=>resolve=r)},badFile:{size:10,text:async()=>'{broken'}});
  const pending=vm.runInContext('selectTimelineFile(oldFile)',ctx);
  await vm.runInContext('selectTimelineFile(badFile)',ctx);
  resolve(JSON.stringify({format:'loop-anything-timeline',timeline:{},state:[],results:[],entries:[]}));await pending;
  assert.equal(field('timeline-import-confirm').disabled,true);
  assert.equal(field('timeline-import-preview').hidden,true);
});

test('import source stays a progress notice without execution snapshots',()=>{
  const {ctx}=context();
  const html=vm.runInContext("importSourceHTML({timeline:{import_source:{exported_at:1}}})",ctx);
  assert.match(html,/Timeline/);assert.doesNotMatch(html,/#run\//);
  assert.doesNotMatch(html,/timeline-carried/);
});

test('local saved results are readable through the Timeline without a source Run link',()=>{
  const {ctx}=context();
  const html=vm.runInContext("savedResultsHTML({timeline:{},results:{records:[{id:'a<1',type:'score',revision:2}],complete:true}},'local')",ctx);
  assert.match(html,/已保存结果/);assert.match(html,/data-result-timeline="local"/);assert.match(html,/data-work-result="a&lt;1"/);assert.doesNotMatch(html,/#run\//);
});

test('work overview 30s urgency triage console surfaces 67.6% degradation even with round strips, unifies active runs + companions, and folds same-owner same-tag completed series',()=>{
  const {ctx}=context({navLink:(r,label)=>`<a href="#${r.type}/${r.id||''}">${label}</a>`});
  const html=vm.runInContext(`workOverviewHTML({
    active_total:1,
    active:[{id:'r1',timeline_id:'tl-r1',title:'Eval A',status:'running',loop_name:'自动研究',created_by:'alice',latest_progress:'第 3 轮 +1.2%',subscribed:true,subscription_label:'👤 alice 私聊',last_activity_at:10}],
    companions:[
      {
        id:'comp-deg',
        timeline_id:'tl-deg',
        title:'Teacher Triple 推理',
        owner:'alice',
        overall_status:'running',
        subscribed:false,
        rounds_overview:{rounds:[{id:'s1',title:'Stage 1'}]},
        anomalies:[{kind:'format_fallback',message:'32.4% 格式回退'}],
        snapshot:{mode:'batch_shards',valid_rate:0.676}
      },
      {id:'comp-done-1',timeline_id:'tl-s1',title:'Stage2 R1 random',owner:'bob',tags:['外部伴随','bob','rerank-ab'],primary_tag:'rerank-ab',topic_group_key:'bob::rerank-ab',overall_status:'completed',north_star:{summary_text:'F1 0.819 基线'},last_activity_at:5},
      {id:'comp-done-2',timeline_id:'tl-s2',title:'Stage2 R2 hard_neg',owner:'bob',tags:['外部伴随','bob','rerank-ab'],primary_tag:'rerank-ab',topic_group_key:'bob::rerank-ab',overall_status:'completed',north_star:{summary_text:'F1 0.831 (+1.2%)'},last_activity_at:6},
      {id:'comp-done-3',timeline_id:'tl-s3',title:'Stage2 R3 coverage_first',owner:'bob',tags:['外部伴随','bob','rerank-ab'],primary_tag:'rerank-ab',topic_group_key:'bob::rerank-ab',overall_status:'completed',north_star:{summary_text:'🏆 最优 F1 0.842 (+2.8%)'},last_activity_at:7},
      {id:'comp-solo-1',timeline_id:'tl-u1',title:'独立摸底实验 A',owner:'bob',tags:['外部伴随','bob'],primary_tag:'',topic_group_key:'',overall_status:'completed',north_star:{summary_text:'F1 0.790'},last_activity_at:3},
      {id:'comp-solo-2',timeline_id:'tl-u2',title:'独立摸底实验 B',owner:'bob',tags:['外部伴随','bob'],primary_tag:'',topic_group_key:'',overall_status:'completed',north_star:{summary_text:'F1 0.801'},last_activity_at:4}
    ],
    active_charts:[{run_id:'r1',run_title:'Eval A',name:'主指标',summary:'best 0.91',series:[{label:'acc',points:[[1,0.8],[2,0.91]]}]}],
    attention:[],
    recent:[],
    goal_count:1,
    goal_needs:[{id:'n1',goal_id:'g1',goal_title:'G',text:'Hidden raw prose',requester:'bob',status:'posted'}]
  },[])`,ctx);

  // Bucket 1: Urgent stop-loss surfaces 67.6% degradation (never swallowed by rounds_overview!), links with ?focus=diagnosis, and flags unsubscribed alert
  assert.match(html,/需介入与止损/);
  assert.match(html,/valid 67\.6% · 32\.4% 格式回退/);
  assert.match(html,/href="#timeline\/tl-deg\?focus=diagnosis"/);
  assert.match(html,/🔕 未绑飞书告警/);

  // Bucket 2: Active GPU progress includes managed Run with loop_name · owner + charts
  assert.match(html,/进行中的任务/);
  assert.match(html,/自动研究 · alice/);
  assert.match(html,/第 3 轮 \+1\.2%/);
  assert.match(html,/运行指标走势/);
  assert.match(html,/best 0\.91/);

  // Bucket 3: 3 completed topics under (bob + #rerank-ab) fold into 1 Series Evolution Row with compare link!
  assert.match(html,/近期完结课题/);
  assert.match(html,/#rerank-ab 专题演进/);
  assert.doesNotMatch(html,/#外部伴随 专题演进|#bob 专题演进/);
  assert.match(html,/🏆 最优 F1 0\.842 \(\+2\.8%\)/);
  assert.match(html,/展开 3 轮课题 ▾/);
  assert.match(html,/href="#work\/compare\?tag=rerank-ab"/);

  // Top bar retains "+ 接入实验目录" quick action & concise goal blocking count pill without dumping raw need text or empty schedules
  assert.match(html,/\+ 接入实验目录/);
  assert.match(html,/协作目标 1 项卡点待协同/);
  assert.doesNotMatch(html,/Hidden raw prose|尚无定时任务|Timeline →/);
});

test('Bidirectional canonical view: #work/timelines/<id> and #work/companions/<id> render the same 3-layer topic detail and collapsible work trail',async()=>{
  const topicFixture={
    topic_kind:'companion',
    timeline_id:'tl-uni-1',
    companion_id:'comp-uni-1',
    timeline:{id:'tl-uni-1',title:'Unified Distill Topic',companion_id:'comp-uni-1',objective:'Distill 1M student',constraints:'valid >= 80%',tags:['distill-v1']},
    companion:{
      id:'comp-uni-1',
      timeline_id:'tl-uni-1',
      title:'Unified Distill Topic',
      owner:'alice',
      path:'/mnt/shared/distill/leaf_job',
      overall_status:'running',
      suggested_parent_workspace:{path:'/mnt/shared/distill',sibling_count:4},
    },
    subscription:{route:'',subscribed:false,preset:'core',morning_digest:true},
    canonical_view:{
      owner:'alice',
      north_star:{
        mode:'research',
        champion:{name:'sft_anchor',metric_name:'F1',metric_value:'0.838',delta_vs_baseline:'+2.1%',guardrail_ok:true,guardrail_text:'✓ 达标',output_path:'/mnt/shared/distill/sft_anchor/ckpt'},
      },
      vitals:[{name:'student_run',five_state:'healthy',progress_pct:60,progress_text:'step 600/1000',eta_text:'ETA 12m'}],
      recent_wave:{total_count:2,items:[
        {name:'student_run',five_state:'healthy',metric_text:'step 600/1000',recipe_diff:['lr=2e-5']},
        {name:'sft_anchor',five_state:'completed',metric_text:'F1 0.838 (+2.1%)',output_path:'/mnt/shared/distill/sft_anchor/ckpt',is_champion:true}
      ]},
      spine:{kind:'research_spine',mainline:[{name:'sft_anchor',role:'champion',metric_text:'F1 0.838'}],falsified_hypotheses:[],engineering_faults:[]},
    },
    entries:[{sequence:1,at:20,kind:'progress',actor:'platform',text:'student_run 推进至 step 600/1000'}],
    has_more:false,
  };

  const fields=new Map();
  const field=id=>{if(!fields.has(id))fields.set(id,{innerHTML:'',textContent:'',hidden:false,querySelectorAll(){return [];},insertAdjacentHTML(_,v){this.innerHTML+=v;}});return fields.get(id);};
  const combinedCtx=vm.createContext({
    document:{addEventListener(){},querySelector(){return null;},querySelectorAll(){return [];}},
    $:field,
    page:'timeline',
    activeRoute:{type:'timeline',id:'tl-uni-1'},
    esc:v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
    runDate:v=>String(v),
    routeHash:r=>`#work/${r.type}s/${r.id}`,
    badge:s=>`<span>${s}</span>`,
    readerJSON:()=>'',
    toast(){},
    safely:fn=>fn(),
    api:async url=>{
      assert.ok(url==='topics/tl-uni-1'||url==='topics/comp-uni-1');
      return topicFixture;
    },
    platformCall:async()=>topicFixture,
  });
  vm.runInContext(fs.readFileSync('loop_anything/web/companion.js','utf8'),combinedCtx);
  vm.runInContext(source,combinedCtx);

  // 1. Open via #work/timelines/tl-uni-1
  await vm.runInContext("showWorkTimeline('tl-uni-1')",combinedCtx);
  assert.match(field('timeline-header-badges').innerHTML,/外部目录 · 只读/);
  assert.match(field('timeline-reroot-slot').innerHTML,/发现上级工作区含 <strong>4<\/strong> 项同组实验/);
  assert.match(field('timeline-toolbar').innerHTML,/🔕 裸跑无飞书告警 · 开启止损/);
  assert.doesNotMatch(field('timeline-toolbar').innerHTML,/Timeline →/);
  const tlLayersHtml=field('timeline-content').innerHTML;
  assert.match(tlLayersHtml,/id="topic-north-star"/);
  assert.match(tlLayersHtml,/🏆 当前最优: <code>sft_anchor<\/code>/);
  assert.match(tlLayersHtml,/id="topic-l1-vitals"/);
  assert.match(tlLayersHtml,/step 600\/1000/);
  assert.match(tlLayersHtml,/目标、限制与工作记录 ▾/);

  // 2. Open via #work/companions/comp-uni-1 -> renders identical 3-layer body
  combinedCtx.page='companion';
  combinedCtx.activeRoute={type:'companion',id:'comp-uni-1'};
  await vm.runInContext("showCompanionPage({type:'companion',id:'comp-uni-1'})",combinedCtx);
  const compLayersHtml=field('companion-detail-content').innerHTML;
  assert.match(compLayersHtml,/id="topic-north-star"/);
  assert.match(compLayersHtml,/🏆 当前最优: <code>sft_anchor<\/code>/);
  assert.match(compLayersHtml,/id="topic-l1-vitals"/);
  assert.match(compLayersHtml,/step 600\/1000/);
  assert.doesNotMatch(field('companion-page-toolbar').innerHTML,/Timeline →/);
});
