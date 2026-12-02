// A team posts without a repository. A separate run publishes an awaited checkpoint.
const {withPlatform,assert}=require('./browser-platform.cjs');

withPlatform(async({page,url,api,tool,startRun,restartAfterCrash})=>{
  const button=(name,scope=page)=>scope.getByRole('button',{name,exact:true});
  const dialog=page.locator('#goal-dialog');
  const tabs=page.getByRole('navigation',{name:'协作目标页面'});
  const boardTab=tabs.getByRole('link',{name:'需求看板'});
  async function submit(name){
    await button(name,dialog).click();
    await dialog.waitFor({state:'hidden'});
  }

  await page.goto(url+'/#work/goals');
  await button('新建目标').click();
  await dialog.getByLabel('名称',{exact:true}).fill('团队调研');
  await dialog.getByLabel('目标',{exact:true}).fill('汇总研究结论');
  await submit('保存');
  await page.getByRole('heading',{name:'团队调研',exact:true}).waitFor();
  const [goal]=(await tool('list_work_goals',{})).goals;
  assert.equal(await page.getByRole('navigation',{name:'主导航'}).getByRole('link',{name:'需求看板'}).count(),0);
  await boardTab.click();
  const scopedBoard=url+'/#work/goals/'+goal.id+'/needs';
  await page.waitForURL(scopedBoard);
  await page.getByRole('heading',{name:'需求看板'}).waitFor();
  assert.equal(await boardTab.getAttribute('aria-current'),'page');
  assert.equal(await page.locator('#board-goal').inputValue(),goal.id);
  assert(await page.locator('#breadcrumbs').getByRole('link',{name:goal.title}).isVisible());
  assert(await page.locator('#goals-nav').evaluate(el=>el.classList.contains('active')));
  await button('发布需求').click();
  await dialog.getByLabel('发布人').fill('小陈');
  await dialog.getByLabel('需要什么？').fill('谁有访谈记录？');
  assert(await dialog.getByLabel('产物所在的 Timeline',{exact:true}).isHidden());
  await submit('发布');
  await page.locator('[data-lane="posted"]').getByRole('link',{name:'谁有访谈记录？'}).waitFor();
  await page.getByRole('link',{name:'谁有访谈记录？',exact:true}).click();
  const need=(await tool('list_goal_needs',{})).needs[0];
  await page.waitForURL(url+'/#work/goals/'+goal.id+'/'+need.id);
  await page.locator('.goal-need').filter({hasText:'谁有访谈记录？'}).waitFor();
  await page.goBack();
  await page.waitForURL(scopedBoard);
  await page.reload();
  await boardTab.waitFor();
  assert.equal(await page.locator('#board-goal').inputValue(),goal.id);
  assert.equal(await button('承接').count(),0);

  const definition={schema_version:2,id:'training-reports',version:'1',name:'训练回报',
    handbook:{instructions:'Use the two reported outcomes.'},records:{report:{type:'object'}},
    nodes:{train:{label:'训练',instructions:'Report the checkpoint for each experiment.',inputs:{},
      outputs:{baseline:{record_type:'report'},candidate:{record_type:'report'}}}}};
  const packed=await api('packages/export',{document:{loop_definition:definition,
    implementations:{train:{options:{event:{kind:'event',event:'measurement'}},default:'event'}}},assets:[]});
  const {key}=await api('packages/install',{base64:packed.base64});
  const turn=await tool('start_run',{key,request_id:'training',title:'甲的训练',objective:'训练两种配置'});
  const {token}=await tool('acquire_run',{run_id:turn.run_id});
  const operate=(name,args)=>api('runs/'+turn.run_id+'/agent',{tool:name,arguments:args,token});
  await operate('add_task',{key:'models',node_id:'train',inputs:{}});
  await operate('finish',{});
  await tool('create_timeline',{title:'甲的训练',objective:'另一批样本'});
  const down=(await tool('create_timeline',{title:'乙的评测',objective:'只评测本次产出的最终权重'})).timeline;
  await tool('update_work_goal',{goal_id:goal.id,revision:goal.revision,change:{timeline_ids:[down.id,turn.timeline_id]}});
  await tool('append_timeline',{timeline_id:turn.timeline_id,key:'epoch',kind:'progress',text:'两组实验正在跑第 4 轮'});
  await page.goto(url+'/#work/timelines/'+down.id);
  async function addWait(port,text){
    await button('关联上游产物').click();
    await dialog.getByLabel('发布人').fill('评估组');
    await dialog.getByLabel('需要上游提供什么？').fill(text);
    const sources=dialog.getByLabel('产物所在的 Timeline',{exact:true});
    const target=sources.locator('option').filter({hasText:'训练两种配置'});
    await target.waitFor({state:'attached'});
    assert.equal(await target.getAttribute('value'),turn.timeline_id);
    const sameTitle=await sources.locator('option').filter({hasText:'甲的训练'}).allTextContents();
    assert.equal(sameTitle.length,2);
    assert(sameTitle.some(t=>t.includes('另一批样本')));
    assert.equal(await sources.locator('option').filter({hasText:'乙的评测'}).textContent(),'乙的评测');
    await sources.selectOption({label:await target.textContent()});
    const output=dialog.getByLabel('产物',{exact:true});
    const ref=await output.locator('option').filter({hasText:new RegExp('train / '+port+' .*待回报')}).getAttribute('value');
    await output.selectOption(ref);
    await submit('关联');
    return JSON.parse(ref);
  }
  const baseline=await addWait('baseline','等基线权重');
  const candidate=await addWait('candidate','等候选权重');
  const card=text=>page.locator('#work-dependencies article').filter({hasText:text});
  await card('等基线权重').getByText(/等待上游回报/).waitFor();
  await card('等候选权重').getByText(/上游 Timeline 动态 · 两组实验正在跑第 4 轮/).waitFor();
  await restartAfterCrash();
  await page.reload();
  await card('等基线权重').getByRole('link',{name:'甲的训练'}).waitFor();
  await api('runs/'+turn.run_id+'/event',{event_id:'finished',name:'measurement',payload:{
    baseline:{stage:'train',status:'skipped',result_ref:'',artifacts:[]},
    candidate:{stage:'train',status:'ready',result_ref:'https://example.org/model-v1',artifacts:[]}}});
  await card('等基线权重').getByText('已跳过',{exact:true}).waitFor({timeout:20000});
  assert(await card('等基线权重').getByText('未提供产物位置',{exact:true}).isVisible());
  assert.equal(await card('等候选权重').locator('.need-report b').textContent(),'ready');
  assert.equal(await card('等候选权重').getByRole('link',{name:'https://example.org/model-v1'}).getAttribute('href'),'https://example.org/model-v1');
  await button('查看完整回报',card('等基线权重')).click();
  await dialog.getByText('skipped',{exact:true}).waitFor();
  await button('关闭',dialog).click();
  await page.locator('#goals-nav').click();
  await boardTab.click();
  await page.waitForURL(url+'/#work/goals/needs');
  const board=page.locator('[data-lane="target"]');
  await board.getByText('未提供产物位置',{exact:true}).waitFor();
  assert(await board.getByRole('link',{name:'https://example.org/model-v1'}).isVisible());
  const items=(await tool('list_goal_needs',{})).needs;
  assert.deepEqual(items.map(n=>n.status).sort(),['posted','reported','reported']);
  assert.deepEqual(items.find(n=>n.text==='等基线权重').target,{timeline_id:turn.timeline_id,...baseline});
  assert.deepEqual(items.find(n=>n.text==='等候选权重').target,{timeline_id:turn.timeline_id,...candidate});
  assert(items.filter(n=>n.target).every(n=>n.consumer_timeline_id===down.id));
  const other=await startRun('待终止的实验');
  const output=(await tool('list_timeline_outputs',{timeline_id:other.turn.timeline_id})).outputs[0];
  await tool('open_goal_need',{key:'stop',text:'等这次实验',requester:'评估组',goal_id:goal.id,
    consumer_timeline_id:down.id,target:{timeline_id:other.turn.timeline_id,id:output.id,revision:output.revision}});
  await api('runs/'+other.turn.run_id+'/command',{action:'terminate'});
  await page.reload();
  await board.getByText(/本次执行已结束，未提交该版本/).waitFor();
  await page.goto(url+'/#work/timelines/'+down.id);
  await card('等这次实验').getByText(/本次执行已结束，未提交该版本/).waitFor();
  assert.equal((await tool('read_work_timeline',{timeline_id:turn.timeline_id})).dependencies.length,0);
}).catch(error=>{console.error(error);process.exitCode=1;});
