// A coordinator sees evidence below their goal and can distinguish same-named contributions.
const {withPlatform,assert}=require('./browser-platform.cjs');

withPlatform(async({page,url,tool})=>{
  async function goal(title,parent){
    const fields={key:title,title,objective:title};
    if(parent)fields.parent_goal_id=parent.id;
    return (await tool('create_work_goal',fields)).goal;
  }
  async function outcome(g,key,title,summary,fields={}){
    return (await tool('publish_goal_result',{key,goal_id:g.id,title,summary,author:'研究员',...fields})).result;
  }
  const root=await goal('比较方法');
  const baseline=await goal('基线',root);
  const audit=await goal('复查',baseline);
  const method=await goal('新方法',root);
  const unrelated=await goal('场地预算');
  const a=await outcome(baseline,'a','评估结果','开发集评分 0.91');
  const b=await outcome(baseline,'b','评估结果','验证集评分 0.80');
  const tl=(await tool('create_timeline',{title:'新方法实验',objective:'复核评分'})).timeline;
  const c=await outcome(method,'c','评估结果','验证集评分 0.84',{timeline_id:tl.id});
  await outcome(audit,'check','数据审核','排除重复样本');
  await outcome(unrelated,'q','场地报价','税费已核实');

  await page.goto(url+'/#work/goals/'+baseline.id);
  const results=page.locator('.goal-panel').filter({has:page.getByRole('heading',{name:'成果与进展'})});
  await results.getByText('排除重复样本',{exact:true}).waitFor();
  assert.equal(await results.getByText('验证集评分 0.84',{exact:true}).count(),0);
  await page.goto(url+'/#work/goals/'+root.id);
  await results.getByText('验证集评分 0.84',{exact:true}).waitFor();
  await results.getByText('排除重复样本',{exact:true}).waitFor();
  assert.equal(await results.getByText('税费已核实',{exact:true}).count(),0);

  await page.getByRole('button',{name:'发布成果',exact:true}).click();
  const dialog=page.locator('#goal-dialog');
  const sources=dialog.getByLabel('采用已有成果（可多选）');
  const labels=await sources.locator('option').allTextContents();
  assert.equal(labels.length,4);
  assert.equal(new Set(labels).size,4);
  assert(labels.some(label=>label.includes('新方法')));
  assert(labels.some(label=>label.includes('基线')&&label.includes('验证集评分 0.80')));
  await sources.selectOption([b.id,c.id]);
  const preview=dialog.locator('[data-source-preview]');
  assert((await preview.innerText()).includes('验证集评分 0.80'));
  assert((await preview.innerText()).includes('验证集评分 0.84'));
  assert(!(await preview.innerText()).includes('开发集评分 0.91'));
  await dialog.getByLabel('署名',{exact:true}).fill('负责人');
  await dialog.getByLabel('标题',{exact:true}).fill('结论');
  await dialog.getByLabel('结论或进展').fill('新方法提高 4 个点');
  await dialog.getByRole('button',{name:'发布',exact:true}).click();
  await dialog.waitFor({state:'hidden'});
  const final=(await tool('read_work_goal',{goal_id:root.id})).results.find(r=>r.title==='结论');
  assert.deepEqual(new Set(final.source_result_ids),new Set([b.id,c.id]));
  assert(!final.source_result_ids.includes(a.id));
  const decision=results.locator('article').filter({has:page.getByText('结论',{exact:true})});
  await decision.getByRole('button',{name:/新方法/}).click();
  await dialog.getByText('验证集评分 0.84',{exact:true}).waitFor();
  assert((await dialog.innerText()).includes('来源目标 · 比较方法 / 新方法'));
  await dialog.getByRole('link',{name:'来源 Timeline'}).click();
  await page.getByRole('heading',{name:'新方法实验',exact:true}).waitFor({state:'attached'});
  assert.equal(await dialog.isVisible(),false,'Source Timeline must be visible after following the reference');
}).catch(e=>{console.error(e);process.exitCode=1;});
