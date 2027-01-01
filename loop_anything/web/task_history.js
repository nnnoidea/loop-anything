'use strict';
(function(root){
  const startTime=e=>e.started_at;
  function rows(run){
    const executions=run.executions || [],byExecution=new Map(executions.map(e=>[e.id,e])),attempts=new Map();
    for(const e of executions){if(!attempts.has(e.task_id))attempts.set(e.task_id,[]);attempts.get(e.task_id).push(e);}
    const tasks=run.tasks || {},producers=new Map();
    for(const w of Object.values(tasks))for(const destination of Object.values(w.spec.outputs || {})){
      const key=destination.id+'@'+((destination.expected_revision || 0)+1);
      if(!['cancelled','stale','skipped'].includes(w.status))producers.set(key,w.id);
    }
    return Object.values(tasks).map((w,index)=>{
      const tries=[...(attempts.get(w.id) || [])].sort((a,b)=>a.created_at-b.created_at);
      const current=byExecution.get(w.execution_id),dependencies=new Set(w.spec.after || []);
      if(current){
        for(const source of Object.values(current.sources || {}))for(const ref of Array.isArray(source)?source:[source]){
          const producer=byExecution.get(ref.execution);if(producer)dependencies.add(producer.task_id);
        }
      }else for(const source of Object.values(w.spec.inputs || {})){
        for(const [index,id] of (source.records || (source.record?[source.record]:[])).entries()){
          const revision=source.revisions?.[index]??source.revision;
          const versions=run.records?.[id] || [],record=revision?versions.find(r=>r.revision===revision):versions.at(-1);
          if(record){const producer=record.tasks || byExecution.get(record.producer)?.task_id;if(producer)dependencies.add(producer);}
          else {const producer=producers.get(id+'@'+(revision || 1));if(producer)dependencies.add(producer);}
        }
      }
      dependencies.delete(w.id);
      return {tasks:w,attempts:tries,started:tries.map(startTime).filter(t=>t!=null).sort((a,b)=>a-b)[0] ?? null,completed:current?.completed_at ?? null,
        round:w.spec.round || null,dependencies:(run.task_dependencies?.[w.id] || [...dependencies]).filter(id=>tasks[id]),index};
    }).sort((a,b)=>(a.started===null)-(b.started===null) || (a.started ?? a.tasks.created_at ?? 0)-(b.started ?? b.tasks.created_at ?? 0) || a.index-b.index);
  }
  function links(run,items=rows(run)){
    const result=[],seen=new Set(),byExecution=new Map((run.executions||[]).map(e=>[e.id,e.task_id]));
    const add=(from,to,kind,arranged=false)=>{
      const key=JSON.stringify([from,to,kind]);
      if(from&&from!==to&&run.tasks[from]&&run.tasks[to]&&!seen.has(key)){
        seen.add(key);result.push({from,to,kind,...(arranged?{arranged:true}:{})});
      }
    };
    for(const item of items){
      const task=item.tasks;
      const creator=byExecution.get(task.origin?.execution||task.origin?.agent);
      for(const id of item.dependencies)add(id,task.id,'dependency',id===creator);
      if(!item.dependencies.includes(creator))add(creator,task.id,'planning');
      if(task.origin?.fallback)for(const issue of task.origin.issues||[])add(issue.task_id,task.id,'recovery');
    }
    return result;
  }
  function groups(items){
    const result=new Map();
    for(const item of items){const key=item.round;if(!result.has(key))result.set(key,[]);result.get(key).push(item);}
    return [...result].map(([round,items])=>({round,items}));
  }
  function businessGraph(run,items=rows(run)){
    const source=id=>run.tasks[id]?.origin?.flow_agent?.task_id;
    const visible=items.filter(i=>!source(i.tasks.id)),ids=new Set(visible.map(i=>i.tasks.id));
    const resolve=id=>{const seen=new Set();while(source(id)&&!seen.has(id)){seen.add(id);id=source(id);}return id;};
    const seen=new Set(),mapped=[];
    for(const edge of links(run,items)){
      const from=resolve(edge.from),to=resolve(edge.to),key=JSON.stringify([from,to,edge.kind]);
      if(from!==to&&ids.has(from)&&ids.has(to)&&!seen.has(key)){seen.add(key);mapped.push({...edge,from,to});}
    }
    return {items:visible,links:mapped};
  }
  function roundMembership(graph,handoffs=new Set()){
    const owners=new Map(),unlabelled=new Map();
    for(const {tasks,round} of graph.items){
      if(round)owners.set(tasks.id,'$round:'+round);
      else if(handoffs.has(tasks.id))owners.set(tasks.id,'$tasks:'+tasks.id);
      else unlabelled.set(tasks.id,[]);
    }
    // Untagged tasks share a group only when recorded dependencies connect them.
    for(const {from,to,kind} of graph.links){
      if(kind!=='dependency'||!unlabelled.has(from)||!unlabelled.has(to))continue;
      unlabelled.get(from).push(to);
      unlabelled.get(to).push(from);
    }
    for(const id of unlabelled.keys()){
      if(owners.has(id))continue;
      const group='$tasks:'+id,queue=[id];
      owners.set(id,group);
      for(const task of queue)for(const peer of unlabelled.get(task)){
        if(owners.has(peer))continue;
        owners.set(peer,group);
        queue.push(peer);
      }
    }
    return owners;
  }
  function roundGraph(graph,expanded,selected,filtered){
    const initial=roundMembership(graph),handoffs=new Set(),inputs=new Map(),forward=new Set();
    const rounds=new Map(graph.items.map(({tasks,round})=>[tasks.id,round]));
    const buckets=new Map(),owners=new Map();
    for(const {from,to,kind} of graph.links){
      if(kind==='dependency'){
        if(!inputs.has(to))inputs.set(to,[]);
        inputs.get(to).push(from);
        if(initial.get(from)!==initial.get(to))forward.add(from);
      }
    }
    for(const {from,to,kind,arranged} of graph.links){
      const group=initial.get(from);
      if(kind!=='planning'&&!arranged)continue;
      const crossGroup=group!==initial.get(to);
      if(rounds.get(from)){
        if(crossGroup)forward.add(from);
      }else if(crossGroup||group.startsWith('$tasks:')&&inputs.get(from)?.length>1)handoffs.add(from);
    }
    for(const item of graph.items){
      if(item.tasks.status==='cancelled')continue;
      const id=item.tasks.id,sources=inputs.get(id)||[];
      const round=rounds.get(id);
      if(round){
        const sourceRounds=new Set(sources.map(source=>rounds.get(source)).filter(Boolean));
        const external=sourceRounds.size-Number(sourceRounds.has(round));
        if(external>1||sourceRounds.size>1&&forward.has(id))handoffs.add(id);
        continue;
      }
      const origins=new Set(sources.map(source=>initial.get(source)));
      const external=origins.size-Number(origins.has(initial.get(id)));
      if(external>1||origins.size>1&&forward.has(id))handoffs.add(id);
    }
    const membership=roundMembership(graph,handoffs);
    for(const item of graph.items){
      if(handoffs.has(item.tasks.id))continue;
      const group=membership.get(item.tasks.id);
      if(!buckets.has(group))buckets.set(group,[]);
      buckets.get(group).push(item);
    }
    for(const [id,members] of buckets){
      const round=members[0].round||'',key=round||id;
      if(!round&&members.length===1&&members[0].tasks.status!=='cancelled')continue;
      const card={id,key,round,members,links:[],open:filtered||expanded.has(key)||members.some(i=>i.tasks.id===selected)};
      for(const item of members)owners.set(item.tasks.id,card);
    }
    const nodes=[];
    for(const item of graph.items){
      const id=item.tasks.id,card=owners.get(id);
      if(!card)nodes.push({id,item,...(handoffs.has(id)?{handoff:true}:{})});
      else if(card.members[0]===item)nodes.push({id:card.id,card});
    }
    const links=new Map();
    for(const link of graph.links){
      const source=owners.get(link.from),target=owners.get(link.to);
      if(source&&source===target){
        if(source.open)source.links.push(link);
        continue;
      }
      const from=source?.id??link.from,to=target?.id??link.to;
      const key=JSON.stringify([from,to,link.kind]);
      if(!links.has(key))links.set(key,{from,to,kind:link.kind,tasks:[]});
      links.get(key).tasks.push(link);
    }
    return {nodes,links:[...links.values()],membership};
  }
  function missingUpstreamNodes(graph,businessLinks=graph.links){
    const missing=new Set();
    if(!graph?.nodes?.length)return missing;
    const hasIncoming=new Set(),hasOutgoing=new Set();
    for(const {from,to} of graph.links||[]){
      if(!from||!to||from===to)continue;
      hasOutgoing.add(from);
      hasIncoming.add(to);
    }
    const isEntry=node=>node.item
      ?Boolean(node.item.tasks?.origin?.entry)
      :Boolean(node.card?.members?.some(m=>m.tasks?.origin?.entry));
    const hasEntryInRun=graph.nodes.some(isEntry);
    if(!hasEntryInRun&&!(businessLinks&&businessLinks.length))return missing;
    const roots=graph.nodes.filter(node=>!hasIncoming.has(node.id));
    if(!hasEntryInRun&&roots.length<=1)return missing;
    const implicitRoot=hasEntryInRun
      ?null
      :(roots.find(node=>hasOutgoing.has(node.id))||roots[0]||null);
    for(const node of roots){
      if(isEntry(node)||node===implicitRoot)continue;
      missing.add(node.id);
    }
    return missing;
  }
  function graphRanks(nodes,links,opts=false){
    const includePlanning=typeof opts==='boolean'?opts:Boolean(opts?.includePlanning);
    const missingUpstream=typeof opts==='object'&&opts?opts.missingUpstream||null:null;
    const order=new Map(nodes.map((node,index)=>[node.id,index]));
    const parentSets=new Map(nodes.map(node=>[node.id,new Set()]));
    for(const {from,to,kind} of links||[]){
      if(from===to||!parentSets.has(from)||!parentSets.has(to))continue;
      if(kind==='dependency'||(includePlanning&&kind==='planning'))parentSets.get(to).add(from);
    }
    const parents=new Map([...parentSets].map(([id,set])=>[id,[...set]]));
    const levels=new Map(),pending=new Set(parents.keys());
    const pendingSourceScc=pendingSet=>{
      const pOut=new Map(),pIn=new Map();
      for(const id of pendingSet){pOut.set(id,[]);pIn.set(id,[]);}
      for(const id of pendingSet){
        for(const from of parents.get(id)){
          if(pendingSet.has(from)){pOut.get(from).push(id);pIn.get(id).push(from);}
        }
      }
      const seen=new Set(),finish=[];
      for(const start of pendingSet){
        if(seen.has(start))continue;
        seen.add(start);
        const stack=[[start,0]];
        while(stack.length){
          const frame=stack[stack.length-1];
          const outs=pOut.get(frame[0]);
          if(frame[1]<outs.length){
            const nxt=outs[frame[1]++];
            if(!seen.has(nxt)){seen.add(nxt);stack.push([nxt,0]);}
          }else{
            finish.push(frame[0]);
            stack.pop();
          }
        }
      }
      const compId=new Map();
      let compCount=0;
      for(let i=finish.length-1;i>=0;i--){
        const root=finish[i];
        if(compId.has(root))continue;
        const cid=compCount++,q=[root];
        compId.set(root,cid);
        for(let qi=0;qi<q.length;qi++){
          for(const prev of pIn.get(q[qi])){
            if(!compId.has(prev)){compId.set(prev,cid);q.push(prev);}
          }
        }
      }
      const hasIn=new Array(compCount).fill(false);
      for(const id of pendingSet){
        const cid=compId.get(id);
        for(const prev of pIn.get(id)){
          if(compId.get(prev)!==cid){hasIn[cid]=true;break;}
        }
      }
      const sources=[];
      for(const id of pendingSet)if(!hasIn[compId.get(id)])sources.push(id);
      return sources.length?sources:[...pendingSet];
    };
    while(pending.size){
      const ready=[...pending].filter(id=>parents.get(id).every(from=>levels.has(from)));
      let batch=ready;
      if(!batch.length){
        // Restrict cycle breaking to source SCCs of pending so acyclic sinks never outrank cycle members.
        let pick=null,pickScore=null;
        for(const id of pendingSourceScc(pending)){
          const list=parents.get(id);
          let resolved=0,unresolved=0;
          for(const from of list){if(levels.has(from))resolved++;else unresolved++;}
          const score=[resolved>0?0:1,unresolved,order.get(id)??0];
          if(!pickScore||score[0]<pickScore[0]||(score[0]===pickScore[0]&&(score[1]<pickScore[1]||(score[1]===pickScore[1]&&score[2]<pickScore[2])))){
            pick=id;pickScore=score;
          }
        }
        batch=[pick];
      }
      for(const id of batch){
        const previous=parents.get(id).filter(from=>levels.has(from));
        levels.set(id,Math.max(0,...previous.map(from=>levels.get(from)+1)));
        pending.delete(id);
      }
    }
    // Pull unanchored (missing-upstream) components down uniformly to align above anchored targets.
    if(missingUpstream&&missingUpstream.size){
      const fwdChildren=new Map(nodes.map(node=>[node.id,[]]));
      const fwdParents=new Map(nodes.map(node=>[node.id,[]]));
      for(const [to,list] of parents){
        for(const from of list){
          if(levels.get(from)<levels.get(to)){
            fwdChildren.get(from).push(to);
            fwdParents.get(to).push(from);
          }
        }
      }
      const anchored=new Set(),queue=[];
      for(const {id} of nodes){
        if(!fwdParents.get(id).length&&!missingUpstream.has(id)){
          anchored.add(id);queue.push(id);
        }
      }
      for(let i=0;i<queue.length;i++){
        for(const child of fwdChildren.get(queue[i])){
          if(!anchored.has(child)){anchored.add(child);queue.push(child);}
        }
      }
      const seen=new Set();
      for(const {id} of nodes){
        if(anchored.has(id)||seen.has(id))continue;
        const comp=[id];seen.add(id);
        for(let i=0;i<comp.length;i++){
          const cur=comp[i];
          for(const peer of [...fwdChildren.get(cur),...fwdParents.get(cur)]){
            if(!anchored.has(peer)&&!seen.has(peer)){seen.add(peer);comp.push(peer);}
          }
        }
        let shift=Infinity;
        for(const u of comp){
          for(const v of fwdChildren.get(u)){
            if(anchored.has(v))shift=Math.min(shift,levels.get(v)-levels.get(u)-1);
          }
        }
        if(Number.isFinite(shift)&&shift>0){
          for(const u of comp)levels.set(u,levels.get(u)+shift);
        }
      }
    }
    return {parents,levels};
  }
  function parallelRows(nodes,links,levels){
    const order=new Map(nodes.map((node,index)=>[node.id,index]));
    const connected=new Set();
    const fwdParents=new Map(nodes.map(node=>[node.id,[]]));
    const fwdChildren=new Map(nodes.map(node=>[node.id,[]]));
    for(const {from,to,kind} of links||[]){
      if(kind==='recovery'||!order.has(from)||!order.has(to)||from===to)continue;
      connected.add(from);connected.add(to);
      if(levels.get(from)<levels.get(to)){
        if(!fwdParents.get(to).includes(from))fwdParents.get(to).push(from);
        if(!fwdChildren.get(from).includes(to))fwdChildren.get(from).push(to);
      }
    }
    const byLevel=new Map(),isolated=[];
    for(const {id} of nodes){
      if(!connected.has(id)){isolated.push(id);continue;}
      const lvl=levels.get(id)??0;
      if(!byLevel.has(lvl))byLevel.set(lvl,[]);
      byLevel.get(lvl).push(id);
    }
    const sortedLevels=[...byLevel.keys()].sort((a,b)=>a-b);
    const rows=sortedLevels.map(lvl=>byLevel.get(lvl).sort((a,b)=>order.get(a)-order.get(b)));
    const pos=new Map(),rowLen=new Map();
    const indexPositions=()=>{
      for(const row of rows){
        const len=row.length||1;
        row.forEach((id,idx)=>{pos.set(id,(idx+0.5)/len);rowLen.set(id,len);});
      }
    };
    const barycenter=(id,neighbors,requireMulti=false)=>{
      let sum=0,count=0;
      for(const n of neighbors){
        if(!pos.has(n))continue;
        if(requireMulti&&(rowLen.get(n)||1)<=1)continue;
        sum+=pos.get(n);count++;
      }
      return count?sum/count:null;
    };
    const sortRow=(row,primaryMap,fallbackMap,unparentedTail=false)=>{
      const base=new Map(row.map((id,idx)=>[id,(idx+0.5)/(row.length||1)]));
      const score=id=>{
        const p=barycenter(id,primaryMap.get(id)||[]);
        if(p!==null)return p;
        const f=fallbackMap?barycenter(id,fallbackMap.get(id)||[],unparentedTail):null;
        if(f!==null)return f;
        return unparentedTail?1.01:base.get(id);
      };
      const scores=new Map(row.map(id=>[id,score(id)]));
      row.sort((a,b)=>{
        const diff=scores.get(a)-scores.get(b);
        return Math.abs(diff)>1e-9?diff:order.get(a)-order.get(b);
      });
    };
    if(rows.length>1){
      indexPositions();
      for(let r=1;r<rows.length;r++){sortRow(rows[r],fwdParents,null,true);indexPositions();}
      for(let r=rows.length-2;r>=0;r--){sortRow(rows[r],fwdChildren,fwdParents,false);indexPositions();}
      for(let r=1;r<rows.length;r++){sortRow(rows[r],fwdParents,fwdChildren,true);indexPositions();}
    }
    if(isolated.length){
      isolated.sort((a,b)=>order.get(a)-order.get(b));
      const maxCols=Math.max(4,...rows.map(r=>r.length));
      for(let i=0;i<isolated.length;i+=maxCols)rows.push(isolated.slice(i,i+maxCols));
    }
    return rows;
  }
  function tracePath(business,seedTaskIds,{includeRecovery=false}={}){
    const seedSet=new Set((seedTaskIds||[]).filter(Boolean));
    const upstreamSet=new Set(),downstreamSet=new Set(),edgeKeys=new Set();
    if(!business||!seedSet.size)return {seedSet,upstreamSet,downstreamSet,edgeKeys};
    const outAdj=new Map(),inAdj=new Map();
    for(const edge of business.links||[]){
      if(!includeRecovery&&edge.kind==='recovery')continue;
      if(!outAdj.has(edge.from))outAdj.set(edge.from,[]);
      outAdj.get(edge.from).push(edge);
      if(!inAdj.has(edge.to))inAdj.set(edge.to,[]);
      inAdj.get(edge.to).push(edge);
    }
    const walk=(adj,nextField,targetSet)=>{
      const visited=new Set(seedSet),queue=[...seedSet];
      for(let i=0;i<queue.length;i++){
        const cur=queue[i];
        for(const edge of adj.get(cur)||[]){
          edgeKeys.add(`${edge.from}->${edge.to}::${edge.kind}`);
          const next=edge[nextField];
          if(!visited.has(next)){
            visited.add(next);
            if(!seedSet.has(next))targetSet.add(next);
            queue.push(next);
          }
        }
      }
    };
    walk(inAdj,'from',upstreamSet);
    walk(outAdj,'to',downstreamSet);
    return {seedSet,upstreamSet,downstreamSet,edgeKeys};
  }
  function readings(fields, progress={}, outputs={}) {
    const scalar=v=>Number.isFinite(v)||typeof v==='boolean'||(typeof v==='string'&&v.trim().length>0);
    // Input context has its own line on the task card; progress keeps its normal fallback.
    const reportFields=Array.isArray(fields)?fields.filter(f=>!String(f?.path).startsWith('inputs.')):[];
    if(reportFields.length){
      const sources={progress,outputs};
      return reportFields.flatMap(field=>{
        if(typeof field?.path!=='string'||!field.label)return [];
        const {path,label,unit}=field;
        const value=path.split('.').reduce((obj,key)=>obj && typeof obj==='object' && Object.hasOwn(obj,key)?obj[key]:undefined,sources);
        return scalar(value)?[{label,value,unit,source:path.split('.')[0]}]:[];
      });
    }
    // These are explicit progress reports. Arbitrary result ports may contain paths or internal IDs.
    const metrics=Object.entries(progress.metrics||{}), reported=progress.progress;
    if(reported && typeof reported==='object')metrics.push(...Object.entries(reported));
    else metrics.push(['进度',reported]);
    metrics.push(['阶段',progress.phase]);
    return metrics.filter(([,v])=>scalar(v)).map(([label,value])=>({label,value,source:'progress'}));
  }
  const api={rows,groups,startTime,links,businessGraph,roundGraph,missingUpstreamNodes,graphRanks,parallelRows,tracePath,readings};if(typeof module!=='undefined' && module.exports)module.exports=api;else root.TaskHistory=api;
})(typeof globalThis!=='undefined'?globalThis:this);
