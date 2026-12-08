// The execution supplies the context. Two concurrent tasks must show their own inputs.
const {withPlatform,assert}=require('./browser-platform.cjs');

withPlatform(async({page,url,api,tool})=>{
  const definition={schema_version:2,id:'input-context',version:'1',name:'实验对照',
    handbook:{instructions:'Observe two experiments.'},records:{},nodes:{train:{label:'训练',instructions:'Wait for data.',
      inputs:{experiment:{type:'object'}},outputs:{},readout:[{path:'inputs.experiment.question',label:'研究问题'}],
      details:[{title:'本次实验',fields:[{label:'假设',sources:[{path:'inputs.experiment.hypothesis'}]}]}]}}};
  const packed=await api('packages/export',{document:{loop_definition:definition,
    implementations:{train:{options:{signal:{kind:'event',event:'done'}},default:'signal'}}},assets:[]});
  const {key}=await api('packages/install',{base64:packed.base64});
  const {run_id}=await tool('start_run',{key,request_id:'pair',title:'对照实验',objective:'比较两个方法'});
  const {token}=await tool('acquire_run',{run_id});
  const ids={};
  for(const name of ['A','B']){
    const result=await tool('edit_tasks',{action:'add_task',run_id,token,key:name,node_id:'train',inputs:{
      experiment:{literal:{question:'验证 '+name+'？',hypothesis:name+' 可以提升召回',private_note:'仅供执行'}}}});
    ids[name]=result.tasks[0].id;
  }
  await tool('finish',{run_id,token});
  await page.goto(url+'/#run/'+run_id);
  await page.locator('[data-task-order="time"]').click();
  for(const [name,id] of Object.entries(ids)){
    const card=page.locator('.process-list [data-task-row="'+id+'"]');
    await card.locator('.task-card-ref').filter({hasText:'研究问题 验证 '+name+'？'}).waitFor();
    assert(!(await card.innerText()).includes('仅供执行'));
    await card.locator('.task-card-main').click();
    await page.locator('#task-detail').getByText(name+' 可以提升召回',{exact:true}).waitFor();
    await page.getByRole('button',{name:'关闭节点详情'}).click();
  }
}).catch(error=>{console.error(error);process.exitCode=1;});
