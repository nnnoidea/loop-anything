'use strict';
(function(root){
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));

  const LOWER_BETTER_RE = /(^|[._\-\s])(loss|err|error|fpr|fnr|false|latency|cost|time|ms|sec|duration|ppl|perplexity)($|[._\-\s])/i;
  const ENDED_STATUSES = new Set(['completed', 'terminated', 'continued']);
  const FAULT_STATUSES = new Set(['fault', 'stale', 'waiting_user', 'approval', 'unresolved']);
  const RUN_ISSUE_TEXT = {
    order_dependency_gap: '前置任务尚未完成',
    upstream_fault: '前置任务执行失败',
    dependency_gap: '缺少上游输出',
    skipped_dependency: '前置任务已跳过',
    dependency_cycle: '任务依赖出现循环',
    missing_implementation: '尚未选定执行方式',
    budget_exhausted: '任务次数已达上限',
    observation_error: '外部监控采集失败',
    invalid_input: '输入数据不可用',
    invalid_completion_rule: '结束条件配置无效',
  };
  const faultLogCache = new Map();
  const CHART_COLORS = ['var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)', 'var(--chart-4)', 'var(--chart-5)', 'var(--chart-6)', 'var(--chart-7)', 'var(--chart-8)'];
  const STEP_META = {
    completed: {icon: '✓', label: '已完成', cls: 'is-completed'},
    running: {icon: '●', label: '进行中', cls: 'is-running'},
    failed: {icon: '✕', label: '失败', cls: 'is-failed'},
    skipped: {icon: '–', label: '已跳过', cls: 'is-skipped'},
    pending: {icon: '○', label: '待执行', cls: 'is-pending'},
  };
  const STATUS_TEXT = {
    planned: '已安排', waiting_user: '等你处理', stale: '状态待确认', continued: '已接续',
    waiting_configuration: '待配置', skipped: '已跳过', running: '运行中', ready: '待执行',
    executing: '执行中', waiting: '等待中', completed: '已完成', paused: '已暂停',
    terminated: '已终止', cancelled: '已取消', fault: '执行失败', failed: '执行失败',
    stalled: '心跳停滞', retrying: '等待重试', blocked: '等待前置', decision: '等待 Agent',
    approval: '等你确认', unresolved: '路由待决策', held: '等待人工放行',
  };

  function isFiniteNum(v){
    return typeof v === 'number' && Number.isFinite(v);
  }

  function toNumeric(v){
    if(isFiniteNum(v))return v;
    if(typeof v === 'string' && v.trim() !== '' && /^-?\d+(\.\d+)?([eE][+-]?\d+)?$/.test(v.trim())){
      const n = Number(v.trim());
      return Number.isFinite(n) ? n : null;
    }
    return null;
  }

  const numFmt = new Intl.NumberFormat('zh-CN', {maximumSignificantDigits: 5});
  function formatVersion(value){
    const ver = String(value ?? '').trim();
    return ver ? (/^v/i.test(ver) ? ver : 'v' + ver) : '';
  }

  function formatPointLabel(label){
    const s = String(label ?? '').trim();
    if(!s)return '';
    return /^\d+$/.test(s) ? `#${s}` : s;
  }

  function formatMetricValue(v){
    return isFiniteNum(v) ? numFmt.format(v) : (v == null || v === '' ? '—' : String(v));
  }

  function formatSignedDelta(delta){
    if(!isFiniteNum(delta))return '—';
    if(Math.abs(delta) < 1e-12)return '0';
    return (delta > 0 ? '+' : '') + numFmt.format(delta);
  }

  function formatShortTime(ts){
    if(!isFiniteNum(ts) || ts <= 0)return '';
    const d = new Date(ts * 1000);
    return d.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false});
  }

  function formatCountdown(targetTs, nowSec){
    if(!isFiniteNum(targetTs) || targetTs <= 0)return '';
    const now = isFiniteNum(nowSec) ? nowSec : (Date.now() / 1000);
    const diff = Math.round(targetTs - now);
    if(diff <= 0)return '即将触发';
    const hrs = Math.floor(diff / 3600);
    const mins = Math.floor((diff % 3600) / 60);
    const secs = diff % 60;
    if(hrs > 0)return `${hrs}h ${mins}m`;
    if(mins > 0)return `${mins}m ${secs}s`;
    return `${secs}s`;
  }

  function formatAge(ts, nowSec){
    if(!isFiniteNum(ts) || ts <= 0)return '';
    const now = isFiniteNum(nowSec) ? nowSec : (Date.now() / 1000);
    const diff = Math.max(0, Math.round(now - ts));
    if(diff < 60)return `${diff}s 前`;
    if(diff < 3600)return `${Math.floor(diff / 60)}m 前`;
    if(diff < 86400)return `${Math.floor(diff / 3600)}h 前`;
    return formatShortTime(ts);
  }

  function isLowerBetterMetric(metricKey, opts){
    const key = String(metricKey || '').trim();
    const scopeId = opts && typeof opts === 'object' && !(opts instanceof Map) ? String(opts.scopeId || '').trim() : '';
    const scopedKey = scopeId ? `${scopeId}::${key}` : '';
    const overrides = opts instanceof Map ? opts : (opts?.polarityOverrides || opts?.overrides || null);
    if(overrides instanceof Map){
      if(scopedKey && overrides.has(scopedKey))return Boolean(overrides.get(scopedKey));
      if(overrides.has(key))return Boolean(overrides.get(key));
    }else if(overrides && typeof overrides === 'object'){
      if(scopedKey && Object.hasOwn(overrides, scopedKey))return Boolean(overrides[scopedKey]);
      if(Object.hasOwn(overrides, key))return Boolean(overrides[key]);
    }
    if(opts && typeof opts === 'object' && typeof opts.higherIsBetter === 'boolean'){
      return !opts.higherIsBetter;
    }
    return LOWER_BETTER_RE.test(key);
  }

  function taskLabelFor(run, task){
    if(!task)return '';
    const node = (task.contract_id && run?.historical_contracts?.[task.contract_id])
      || run?.loop_definition?.nodes?.[task.spec?.node]
      || null;
    return node?.label || task.spec?.node || task.id || '';
  }

  function isFlowAgentTask(run, task){
    if(!task)return false;
    if(task.spec?.node === '$flow_agent' || task.origin?.flow_agent)return true;
    const node = run?.loop_definition?.nodes?.[task.spec?.node];
    return node?.builtin === 'flow_agent';
  }

  function activeRunTasks(value){
    if(!value || value.superseded_by || !['running', 'paused'].includes(value.status))return [];
    const attempts = new Map((value.executions || []).map(attempt => [attempt.id, attempt]));
    return Object.values(value.tasks || {}).filter(task => {
      const attempt = attempts.get(task.execution_id);
      const progress = attempt?.activity_progress;
      if(attempt?.implementation?.kind === 'external' && progress){
        return ['executing', 'waiting'].includes(task.status) && !attempt.observation_error &&
          progress.classification !== 'resource_wait' &&
          (['running', 'startup'].includes(progress.classification) ||
            ['RUNNING', 'STARTED'].includes(String(progress.external_status).toUpperCase()));
      }
      if(task.status === 'executing')return !attempt?.observation_error;
      if(task.status === 'decision')return Boolean(attempt?.worker_active);
      return task.status === 'waiting' && attempt?.implementation?.kind === 'loop' && attempt.child_status === 'running';
    });
  }

  function collectRunEdges(run){
    if(!run || !run.tasks)return [];
    if(root.TaskHistory && typeof root.TaskHistory.links === 'function'){
      try{ return root.TaskHistory.links(run); }catch(_){}
    }
    const edges = [], seen = new Set();
    const byExec = new Map((run.executions || []).map(e => [e.id, e.task_id]));
    const add = (from, to, kind) => {
      if(!from || !to || from === to || !run.tasks[from] || !run.tasks[to])return;
      const key = `${from}->${to}::${kind}`;
      if(seen.has(key))return;
      seen.add(key);
      edges.push({from, to, kind});
    };
    for(const task of Object.values(run.tasks)){
      const deps = new Set(run.task_dependencies?.[task.id] || task.spec?.after || []);
      const creator = byExec.get(task.origin?.execution || task.origin?.agent);
      for(const dep of deps)add(dep, task.id, 'dependency');
      if(creator && !deps.has(creator))add(creator, task.id, 'planning');
      if(task.origin?.fallback){
        for(const issue of (task.origin.issues || []))add(issue.task_id, task.id, 'recovery');
      }
    }
    return edges;
  }

  function buildEdgeAdjacency(run){
    const allEdges = collectRunEdges(run);
    const outAdj = new Map(), inAdj = new Map();
    for(const edge of allEdges){
      if(!outAdj.has(edge.from))outAdj.set(edge.from, []);
      outAdj.get(edge.from).push(edge);
      if(!inAdj.has(edge.to))inAdj.set(edge.to, []);
      inAdj.get(edge.to).push(edge);
    }
    return {outAdj, inAdj};
  }

  function computeBlastRadius(run, taskId, precomputed = null){
    const empty = {taskId: taskId || '', upstream: [], downstream: [], upstreamSet: new Set(), downstreamSet: new Set(), edges: []};
    if(!run || !taskId || !run.tasks?.[taskId])return empty;
    const {outAdj, inAdj} = precomputed || buildEdgeAdjacency(run);
    const bfs = (start, adj, dirField) => {
      const visited = new Set([start]);
      const order = [];
      const hitEdges = [];
      const queue = [start];
      while(queue.length){
        const cur = queue.shift();
        for(const edge of (adj.get(cur) || [])){
          const next = edge[dirField];
          hitEdges.push(edge);
          if(!visited.has(next)){
            visited.add(next);
            order.push(next);
            queue.push(next);
          }
        }
      }
      visited.delete(start);
      return {order, set: visited, edges: hitEdges};
    };
    const down = bfs(taskId, outAdj, 'to');
    const up = bfs(taskId, inAdj, 'from');
    const edgeSeen = new Set();
    const blastEdges = [];
    for(const edge of [...up.edges, ...down.edges]){
      const k = `${edge.from}->${edge.to}::${edge.kind}`;
      if(!edgeSeen.has(k)){ edgeSeen.add(k); blastEdges.push(edge); }
    }
    return {
      taskId,
      upstream: up.order,
      downstream: down.order,
      upstreamSet: up.set,
      downstreamSet: down.set,
      edges: blastEdges,
    };
  }

  function extractBoundedProgress(progress){
    if(!progress || typeof progress !== 'object')return null;
    const pct = toNumeric(progress.percent ?? progress.pct ?? progress.progress_pct);
    if(pct !== null && pct >= 0 && pct <= 100){
      return {percent: Math.round(pct * 10) / 10, label: `${Math.round(pct * 10) / 10}%`};
    }
    const step = toNumeric(progress.step ?? progress.current ?? progress.completed ?? progress.done);
    const total = toNumeric(progress.total ?? progress.total_steps ?? progress.max_steps);
    if(step !== null && total !== null && total > 0 && step >= 0 && step <= total){
      const p = Math.min(100, Math.max(0, (step / total) * 100));
      return {percent: Math.round(p * 10) / 10, label: `${step}/${total}`};
    }
    if(typeof progress.progress === 'string'){
      const mPct = progress.progress.match(/(\d+(?:\.\d+)?)\s*%/);
      if(mPct){
        const val = Number(mPct[1]);
        if(val >= 0 && val <= 100)return {percent: Math.round(val * 10) / 10, label: `${val}%`};
      }
      const mFrac = progress.progress.match(/(\d+)\s*\/\s*(\d+)/);
      if(mFrac){
        const a = Number(mFrac[1]), b = Number(mFrac[2]);
        if(b > 0 && a >= 0 && a <= b)return {percent: Math.round((a / b) * 1000) / 10, label: `${a}/${b}`};
      }
    }
    return null;
  }

  function normalizeSeriesPoints(rawPoints, pointLabels){
    const labelsArr = Array.isArray(pointLabels) ? pointLabels : null;
    const pts = [];
    for(const [idx, p] of (rawPoints || []).entries()){
      const extLbl = labelsArr && labelsArr[idx] != null ? String(labelsArr[idx]).trim() : '';
      if(Array.isArray(p) && p.length >= 2){
        const y = toNumeric(p[1]);
        if(y === null)continue;
        const x = toNumeric(p[0]) ?? (idx + 1);
        const explicit = p[2] != null && String(p[2]).trim() !== '' ? String(p[2]).trim() : extLbl;
        pts.push({x, y, label: explicit || String(p[0]), hasExplicitLabel: Boolean(explicit)});
      }else if(p && typeof p === 'object'){
        const y = toNumeric(p.y ?? p.value);
        if(y === null)continue;
        const x = toNumeric(p.x ?? p.step) ?? (idx + 1);
        const rawLbl = p.label ?? p.round;
        const explicit = rawLbl != null && String(rawLbl).trim() !== '' ? String(rawLbl).trim() : extLbl;
        pts.push({x, y, label: explicit || String(x), hasExplicitLabel: Boolean(explicit), at: toNumeric(p.at)});
      }
    }
    return pts;
  }

  function enrichSeriesPointLabels(seriesPool, rounds){
    const roundList = Array.isArray(rounds) ? rounds : [];
    const completedRounds = roundList.filter(r => r && r.hasCompletedResult !== false && !r.allCancelled);
    const isMeaningful = lbl => {
      const s = String(lbl ?? '').trim();
      return Boolean(s) && !/^\d+$/.test(s);
    };
    for(const series of (seriesPool || [])){
      const pts = series?.points || [];
      if(!pts.length)continue;
      const byStep = new Map();
      for(const r of roundList){
        const st = toNumeric(r?.step);
        if(st !== null && isMeaningful(r.label) && !byStep.has(st))byStep.set(st, String(r.label).trim());
      }
      for(const [idx, pt] of pts.entries()){
        const cur = String(pt.label ?? '').trim();
        if(pt.hasExplicitLabel && isMeaningful(cur)){
          pt.label = cur;
          continue;
        }
        let resolved = '';
        if(byStep.has(pt.x)){
          resolved = byStep.get(pt.x);
        }else if(roundList.length === pts.length && isMeaningful(roundList[idx]?.label)){
          resolved = String(roundList[idx].label).trim();
        }else if(completedRounds.length === pts.length && isMeaningful(completedRounds[idx]?.label)){
          resolved = String(completedRounds[idx].label).trim();
        }else{
          const candidate = roundList[idx] || completedRounds[idx];
          if(candidate && isMeaningful(candidate.label) && isFiniteNum(candidate.metrics?.[series.key]) && Math.abs(candidate.metrics[series.key] - pt.y) < 1e-12){
            resolved = String(candidate.label).trim();
          }
        }
        pt.label = formatPointLabel(resolved || cur);
      }
    }
  }

  function buildNorthStar(seriesPool, opts){
    const available = seriesPool.filter(s => s && s.points && s.points.length > 0);
    if(!available.length)return null;
    const wantedKey = String(opts?.selectedMetric || '').trim();
    const defaultKey = String(opts?.defaultMetric || '').trim();
    const findMatch = k => k ? available.find(s => s.key === k || s.label === k || String(s.key || '').toLowerCase() === k.toLowerCase()) : null;
    const active = findMatch(wantedKey) || findMatch(defaultKey) || available[0];
    const pts = active.points;
    const higherHint = typeof active.higherIsBetter === 'boolean' ? active.higherIsBetter : undefined;
    const lowerBetter = isLowerBetterMetric(active.key || active.label, {
      scopeId: opts?.scopeId || '',
      polarityOverrides: opts?.polarityOverrides,
      higherIsBetter: higherHint,
    });
    const latest = pts[pts.length - 1];
    const baseline = pts[0];
    if(pts.length === 1){
      return {
        metricKey: active.key || active.label,
        metricLabel: active.label || active.key,
        unit: active.unit || '',
        lowerBetter,
        pointCount: 1,
        singlePoint: true,
        baseline,
        champion: latest,
        latest,
        deltaFromBaseline: 0,
        deltaFromChampion: 0,
        regressed: false,
        sparkline: {label: active.label, values: [latest.y], latest: latest.y},
        series: available,
        availableMetrics: available.map(s => ({key: s.key || s.label, label: s.label || s.key})),
      };
    }
    let champion = pts[0];
    for(const pt of pts){
      if(lowerBetter ? pt.y < champion.y : pt.y > champion.y)champion = pt;
    }
    const deltaFromBaseline = latest.y - baseline.y;
    const deltaFromChampion = latest.y - champion.y;
    const regressed = lowerBetter ? (latest.y > champion.y + 1e-12) : (latest.y < champion.y - 1e-12);
    const baselineImproved = lowerBetter ? (champion.y < baseline.y - 1e-12) : (champion.y > baseline.y + 1e-12);
    return {
      metricKey: active.key || active.label,
      metricLabel: active.label || active.key,
      unit: active.unit || '',
      lowerBetter,
      pointCount: pts.length,
      singlePoint: false,
      baseline,
      champion,
      latest,
      deltaFromBaseline,
      deltaFromChampion,
      regressed,
      baselineImproved,
      sparkline: {label: active.label, values: pts.map(p => p.y).slice(-20), latest: latest.y},
      series: available,
      availableMetrics: available.map(s => ({key: s.key || s.label, label: s.label || s.key})),
    };
  }

  function extractNativeSeries(run){
    const result = [];
    const seen = new Set();
    for(const ch of (run.charts || [])){
      for(const line of (ch.series || [])){
        const pts = normalizeSeriesPoints(line.points, line.point_labels);
        if(!pts.length)continue;
        const label = String(line.label || ch.name || 'metric');
        const key = label;
        if(seen.has(key))continue;
        seen.add(key);
        result.push({
          key, label, chartName: ch.name || '', summary: ch.summary || '',
          unit: line.unit || '',
          higherIsBetter: typeof line.higher_is_better === 'boolean' ? line.higher_is_better : undefined,
          points: pts,
        });
      }
    }
    if(result.length)return result;

    // Fallback: numeric output_readout across completed tasks
    const byMetric = new Map();
    const byExec = new Map((run.executions || []).map(e => [e.id, e]));
    const completed = Object.values(run.tasks || {})
      .filter(t => t.status === 'completed' && !isFlowAgentTask(run, t))
      .map(t => ({task: t, attempt: byExec.get(t.execution_id)}))
      .filter(x => x.attempt && Array.isArray(x.attempt.output_readout) && x.attempt.output_readout.length)
      .sort((a, b) => (a.attempt.completed_at || a.attempt.started_at || a.task.created_at || 0) - (b.attempt.completed_at || b.attempt.started_at || b.task.created_at || 0));

    for(const {task, attempt} of completed){
      for(const reading of attempt.output_readout){
        const val = toNumeric(reading?.value);
        if(val === null || !reading?.label)continue;
        const key = String(reading.label);
        if(!byMetric.has(key))byMetric.set(key, {key, label: key, unit: reading.unit || '', points: []});
        const bucket = byMetric.get(key);
        bucket.points.push({
          x: bucket.points.length + 1,
          y: val,
          label: task.spec?.round || task.spec?.ref || taskLabelFor(run, task),
          at: attempt.completed_at || attempt.started_at || task.created_at || null,
          taskId: task.id,
        });
      }
    }
    return [...byMetric.values()];
  }

  function extractExternalSeries(topic){
    const result = [];
    const seen = new Set();
    const pm = topic.primary_metric && typeof topic.primary_metric === 'object' ? topic.primary_metric : null;
    const pmHigher = pm && typeof pm.higher_is_better === 'boolean' ? pm.higher_is_better : undefined;

    for(const ch of (topic.charts || [])){
      for(const line of (ch.series || [])){
        const pts = normalizeSeriesPoints(line.points, line.point_labels);
        if(!pts.length)continue;
        const label = String(line.label || ch.name || 'metric');
        if(seen.has(label))continue;
        seen.add(label);
        const matchesPm = pm && String(pm.name || '').toLowerCase() === label.toLowerCase();
        result.push({
          key: label, label, chartName: ch.name || '', summary: ch.summary || '',
          unit: line.unit || '',
          higherIsBetter: typeof line.higher_is_better === 'boolean' ? line.higher_is_better : (matchesPm ? pmHigher : undefined),
          points: pts,
        });
      }
    }
    if(result.length){
      if(pm && pm.name != null){
        const pmVal = toNumeric(pm.value);
        const pmName = String(pm.name);
        if(pmVal !== null && !result.some(s => String(s.key || '').toLowerCase() === pmName.toLowerCase())){
          result.unshift({key: pmName, label: pmName, chartName: '', unit: pm.unit || '', higherIsBetter: pmHigher, points: [{x: 1, y: pmVal, label: '当前'}]});
        }
      }
      return result;
    }

    // Fallback 1: topic.rounds[].metrics
    const byMetric = new Map();
    const rounds = Array.isArray(topic.rounds) ? topic.rounds : [];
    for(const [idx, r] of rounds.entries()){
      const metrics = r?.metrics && typeof r.metrics === 'object' ? r.metrics : {};
      for(const [k, rawVal] of Object.entries(metrics)){
        const val = toNumeric(rawVal);
        if(val === null)continue;
        if(!byMetric.has(k)){
          const matchesPm = pm && String(pm.name || '').toLowerCase() === k.toLowerCase();
          byMetric.set(k, {key: k, label: k, chartName: '', unit: '', higherIsBetter: matchesPm ? pmHigher : undefined, points: []});
        }
        const bucket = byMetric.get(k);
        bucket.points.push({
          x: toNumeric(r.step) ?? (idx + 1),
          y: val,
          label: r.label || r.id || `#${idx + 1}`,
          at: toNumeric(r.at),
        });
      }
    }
    if(byMetric.size){
      const list = [...byMetric.values()];
      if(pm && pm.name != null){
        const pmVal = toNumeric(pm.value);
        const pmName = String(pm.name);
        if(pmVal !== null && !list.some(s => String(s.key || '').toLowerCase() === pmName.toLowerCase())){
          list.unshift({key: pmName, label: pmName, chartName: '', unit: pm.unit || '', higherIsBetter: pmHigher, points: [{x: 1, y: pmVal, label: '当前'}]});
        }
      }
      return list;
    }

    // Fallback 2: sparkline or single primary_metric
    if(topic.sparkline && Array.isArray(topic.sparkline.values) && topic.sparkline.values.length){
      const pts = topic.sparkline.values
        .map((v, i) => ({x: i + 1, y: toNumeric(v), label: `#${i + 1}`}))
        .filter(p => p.y !== null);
      if(pts.length){
        const label = String(topic.sparkline.label || pm?.name || 'metric');
        return [{key: label, label, unit: '', higherIsBetter: pmHigher, points: pts}];
      }
    }
    if(pm && pm.name != null){
      const val = toNumeric(pm.value);
      if(val !== null){
        return [{key: String(pm.name), label: String(pm.name), unit: pm.unit || '', higherIsBetter: pmHigher, points: [{x: 1, y: val, label: '当前'}]}];
      }
    }
    return [];
  }

  function classifyRounds(rounds, northStar){
    const hasNumeric = Boolean(northStar && northStar.pointCount >= 2);
    const lowerBetter = northStar ? northStar.lowerBetter : false;
    let bestSoFar = null;
    const championVal = northStar ? northStar.champion.y : null;

    for(const r of rounds){
      if(r.faults && r.faults.length > 0 && !r.hasCompletedResult){
        r.outcome = 'engineering_fault';
      }else if(r.allCancelled){
        r.outcome = 'cancelled';
      }else if(r.isActive){
        r.outcome = 'active';
      }else if(hasNumeric && isFiniteNum(r.metricValue)){
        if(bestSoFar === null){
          r.outcome = (Math.abs(r.metricValue - championVal) < 1e-12) ? 'champion' : 'baseline';
          bestSoFar = r.metricValue;
        }else{
          const better = lowerBetter ? (r.metricValue < bestSoFar - 1e-12) : (r.metricValue > bestSoFar + 1e-12);
          r.metricDelta = r.metricValue - bestSoFar;
          if(Math.abs(r.metricValue - championVal) < 1e-12){
            r.outcome = 'champion';
          }else if(better){
            r.outcome = 'improved';
          }else{
            r.outcome = 'non_improving';
          }
          if(better)bestSoFar = r.metricValue;
        }
      }else{
        r.outcome = r.faults && r.faults.length ? 'engineering_fault' : 'baseline';
      }
    }
    // Auto-collapse non-improving rounds ONLY when numeric series exists AND >= 4 rounds
    // NEVER collapse rounds that have faults or cancellations
    const allowCollapse = hasNumeric && rounds.length >= 4;
    for(const r of rounds){
      const hasIssue = Boolean((r.faults && r.faults.length > 0) || (r.cancellations && r.cancellations.length > 0));
      r.shouldCollapse = Boolean(allowCollapse && r.outcome === 'non_improving' && !hasIssue);
    }
    return rounds;
  }

  function adaptNativeRun(run, opts){
    const nowSec = isFiniteNum(opts?.nowSec) ? opts.nowSec : (Date.now() / 1000);
    const tasks = Object.values(run.tasks || {});
    const executions = run.executions || [];
    const byExec = new Map(executions.map(e => [e.id, e]));
    const attemptsByTask = new Map();
    for(const e of executions){
      if(!attemptsByTask.has(e.task_id))attemptsByTask.set(e.task_id, []);
      attemptsByTask.get(e.task_id).push(e);
    }

    const ended = ENDED_STATUSES.has(run.status) || Boolean(run.superseded_by);
    const hardFaults = [];
    const softGates = [];
    const observerRetries = [];

    if(!ended){
      const seenAttentionTasks = new Set();
      let edgeAdjacency = null;
      const blastFor = tid => {
        if(!tid)return null;
        if(!edgeAdjacency)edgeAdjacency = buildEdgeAdjacency(run);
        return computeBlastRadius(run, tid, edgeAdjacency);
      };
      if(run.attention_error){
        hardFaults.push({
          id: 'run:attention_error',
          kind: 'attention_error',
          taskId: '',
          title: 'Run 需介入处理',
          round: '',
          summary: String(run.attention_error),
          excerpt: '',
          hasErrorTail: false,
          blastRadius: null,
          canRetry: false,
          retryLabel: '',
          isApproval: false,
          isWaitingUser: false,
          isStall: false,
          isHookControl: false,
        });
      }

      for(const task of tasks){
        const attempt = byExec.get(task.execution_id) || (attemptsByTask.get(task.id) || []).at(-1);
        const obsErr = Boolean(attempt?.observation_error);
        const isFaultLike = FAULT_STATUSES.has(task.status) || obsErr;
        if(isFaultLike){
          seenAttentionTasks.add(task.id);
          const blast = blastFor(task.id);
          const disp = run.task_dispositions?.[task.id]?.reason || '';
          const summary = disp
            || (obsErr ? '监控采集失败，外部任务状态待确认。' : '')
            || attempt?.failure_summary
            || task.failure_summary
            || (task.status === 'approval' ? '等待你确认审批后继续推进。' : '')
            || (task.status === 'waiting_user' ? '等待人工处理或输入后继续。' : '')
            || (task.status === 'unresolved' ? '路由未命中确定性规则，等待决策。' : '')
            || '执行失败，请检查日志或重试。';
          hardFaults.push({
            id: `task:${task.id}`,
            kind: obsErr ? 'observation_error' : task.status,
            taskId: task.id,
            title: taskLabelFor(run, task),
            round: task.spec?.round || '',
            summary,
            excerpt: attempt?.error_tail || '',
            hasErrorTail: Boolean(attempt?.has_error_tail || attempt?.error_tail),
            blastRadius: blast,
            canRetry: ['fault', 'stale', 'waiting_user'].includes(task.status) || obsErr,
            retryLabel: obsErr ? '恢复监控' : '重试任务',
            isApproval: task.status === 'approval' || attempt?.status === 'approval',
            isWaitingUser: task.status === 'waiting_user',
            isStall: false,
            isHookControl: false,
            agentExecId: attempt?.implementation?.kind === 'agent' ? attempt.id : '',
          });
        }else if(task.status === 'waiting' && attempt && !attempt.observation_error && Number(attempt.check_error_count) > 0){
          seenAttentionTasks.add(task.id);
          observerRetries.push({
            taskId: task.id,
            title: taskLabelFor(run, task),
            round: task.spec?.round || '',
            count: Number(attempt.check_error_count),
            limit: Number(attempt.check_error_limit) || 0,
            wakeAt: attempt.wake_at ?? null,
            etaText: formatCountdown(attempt.wake_at, nowSec),
            summary: attempt.check_error_summary || '外部状态轮询瞬时失败，平台正按退避策略自动重试。',
            blastRadius: blastFor(task.id),
          });
        }else if(task.status === 'decision' && !attempt?.worker_active){
          seenAttentionTasks.add(task.id);
          hardFaults.push({
            id: `decision:${task.id}`,
            kind: 'decision',
            taskId: task.id,
            title: taskLabelFor(run, task),
            round: task.spec?.round || '',
            summary: '等待 Agent 接入并执行决策。',
            excerpt: '',
            hasErrorTail: false,
            blastRadius: blastFor(task.id),
            canRetry: false,
            retryLabel: '',
            isApproval: false,
            isWaitingUser: false,
            isStall: false,
            isHookControl: false,
            agentExecId: attempt?.implementation?.kind === 'agent' ? attempt.id : '',
          });
        }
      }

      for(const firing of (run.hook_firings || [])){
        if(!firing || firing.status !== 'held')continue;
        const tid = firing.tasks || '';
        if(tid)seenAttentionTasks.add(tid);
        const task = tid ? run.tasks?.[tid] : null;
        const action = firing.action || 'soft_gate';
        softGates.push({
          id: firing.id,
          hook: firing.hook || '',
          taskId: tid,
          title: firing.title || (task ? taskLabelFor(run, task) : tid || '待放行节点'),
          action,
          ref: firing.ref || '',
          whyPivoted: firing.why_pivoted || '',
          recipeDiff: Array.isArray(firing.recipe_diff) ? firing.recipe_diff : [],
          expiresAt: action === 'soft_gate' ? (firing.expires_at ?? null) : null,
          pausedAt: firing.paused_at ?? null,
          seconds: firing.seconds ?? null,
          isPaused: Boolean(firing.paused_at || run.status === 'paused'),
          etaText: action !== 'soft_gate' ? '人工确认门禁（无自动放行）' : ((firing.paused_at || run.status === 'paused') ? '倒计时已暂停' : formatCountdown(firing.expires_at, nowSec)),
          blastRadius: blastFor(tid),
        });
      }

      // Surface remaining non-task platform attention signals (parity with runAttentionItems)
      for(const item of (run.agent_tasks?.items || [])){
        const tid = item?.task_id && run.tasks?.[item.task_id] ? item.task_id : '';
        if(tid && seenAttentionTasks.has(tid))continue;
        const task = tid ? run.tasks[tid] : null;
        if(item.kind === 'task' && (task?.status === 'executing' || byExec.get(task?.execution_id)?.worker_active))continue;
        if(tid)seenAttentionTasks.add(tid);
        const title = item.kind === 'request'
          ? '用户请求'
          : (item.notification_id ? '通知发送失败' : (item.kind === 'task' ? '等待 Agent' : (RUN_ISSUE_TEXT[item.reason?.kind] || '运行状态待确认')));
        const summary = item.kind === 'request' && typeof item.reason === 'string'
          ? item.reason
          : (task ? `${taskLabelFor(run, task)} · ${title}` : (item.notification_id ? '通知投递异常，请在「通知与控制」检查渠道或重试。' : title));
        hardFaults.push({
          id: `agent-task:${item.id || tid || hardFaults.length}`,
          kind: item.notification_id ? 'notification_fault' : (item.reason?.kind || item.kind || 'attention'),
          taskId: tid,
          title: task ? taskLabelFor(run, task) : title,
          round: task?.spec?.round || '',
          summary,
          excerpt: '',
          hasErrorTail: false,
          blastRadius: blastFor(tid),
          canRetry: false,
          retryLabel: '',
          isApproval: false,
          isWaitingUser: false,
          isStall: false,
          isHookControl: Boolean(item.notification_id),
        });
      }

      for(const item of (run.agent_tasks?.waiting || [])){
        if(item?.status === 'waiting_configuration' && item.notification_id){
          hardFaults.push({
            id: `notify-wait:${item.id || item.notification_id}`,
            kind: 'waiting_configuration',
            taskId: '',
            title: '通知渠道未配置',
            round: '',
            summary: '通知渠道尚未配置，消息暂未送达。请前往「通知与控制」配置出口。',
            excerpt: '',
            hasErrorTail: false,
            blastRadius: null,
            canRetry: false,
            retryLabel: '',
            isApproval: false,
            isWaitingUser: false,
            isStall: false,
            isHookControl: true,
          });
        }
      }

      if((run.agent_sessions || []).some(o => o?.recovery_required)){
        hardFaults.push({
          id: 'session:recovery_required',
          kind: 'session_recovery',
          taskId: '',
          title: 'Agent 会话待确认',
          round: '',
          summary: '检测到中断的 Agent 会话，请在对话中核对并恢复会话，避免重复提交。',
          excerpt: '',
          hasErrorTail: false,
          blastRadius: null,
          canRetry: false,
          retryLabel: '',
          isApproval: false,
          isWaitingUser: false,
          isStall: false,
          isHookControl: false,
        });
      }
    }

    const mode = ended ? 'completed' : ((hardFaults.length || softGates.length || observerRetries.length) ? 'needs_action' : 'healthy_running');
    const urgencyTone = mode !== 'needs_action' ? 'none' : (hardFaults.length > 0 ? 'danger' : 'warning');

    const seriesPool = extractNativeSeries(run);

    // Collect $flow_agent decisions
    const flowDecisions = [];
    for(const task of tasks){
      if(!isFlowAgentTask(run, task))continue;
      const attempt = byExec.get(task.execution_id) || (attemptsByTask.get(task.id) || []).at(-1);
      if(!attempt?.decision_summary)continue;
      flowDecisions.push({
        taskId: task.id,
        sourceTaskId: task.origin?.flow_agent?.task_id || '',
        round: task.spec?.round || (task.origin?.flow_agent?.task_id ? (run.tasks?.[task.origin.flow_agent.task_id]?.spec?.round || '') : ''),
        status: task.status,
        at: attempt.completed_at || attempt.started_at || task.created_at || 0,
        conclusion: attempt.decision_summary.conclusion || '',
        nextStep: attempt.decision_summary.next_step || '',
        rationale: attempt.decision_summary.rationale || '',
      });
    }
    flowDecisions.sort((a, b) => a.at - b.at);

    // Active pulse tasks (0px in Mode 3)
    const liveTasks = ended ? [] : activeRunTasks(run).map(task => {
      const attempt = byExec.get(task.execution_id) || (attemptsByTask.get(task.id) || []).at(-1);
      const progress = attempt?.activity_progress || null;
      const bounded = extractBoundedProgress(progress);
      const readouts = (attempt?.output_readout?.length ? attempt.output_readout : [])
        .concat(progress && typeof progress.phase === 'string' && progress.phase ? [{label: '阶段', value: progress.phase}] : []);
      return {
        taskId: task.id,
        label: taskLabelFor(run, task),
        round: task.spec?.round || '',
        ref: task.spec?.ref || '',
        status: task.status,
        statusLabel: (task.status === 'waiting' && attempt?.implementation?.kind === 'external' && String(progress?.external_status || '').toUpperCase() === 'RUNNING')
          ? '外部运行中'
          : (STATUS_TEXT[task.status] || task.status),
        boundedProgress: bounded,
        freshnessAt: attempt?.activity_progress_at || attempt?.started_at || task.created_at || null,
        freshnessText: formatAge(attempt?.activity_progress_at || attempt?.started_at, nowSec),
        readouts: readouts.slice(0, 4),
        isAgent: attempt?.implementation?.kind === 'agent',
        agentExecId: attempt?.implementation?.kind === 'agent' ? attempt.id : '',
        workerActive: Boolean(attempt?.worker_active),
      };
    });

    // Deliverable files across completed attempts (Champion / Latest prioritized)
    const artifactItems = [];
    const completedAttempts = executions
      .filter(e => Array.isArray(e.result_files) && e.result_files.length)
      .sort((a, b) => (b.completed_at || b.started_at || 0) - (a.completed_at || a.started_at || 0));
    const seenArtifacts = new Set();
    for(const att of completedAttempts){
      const t = run.tasks?.[att.task_id];
      for(const f of att.result_files){
        if(!f?.file)continue;
        const qs = `execution=${encodeURIComponent(att.id)}&output=${encodeURIComponent(f.file.port)}&path=${encodeURIComponent(JSON.stringify(f.file.path || []))}`;
        const href = `/api/runs/${encodeURIComponent(run.id)}/artifact?${qs}`;
        if(seenArtifacts.has(href))continue;
        seenArtifacts.add(href);
        artifactItems.push({
          label: f.label || f.file.name,
          name: f.file.name,
          href,
          round: t?.spec?.round || '',
          taskId: att.task_id,
          taskLabel: t ? taskLabelFor(run, t) : att.node,
        });
      }
    }

    // Include any pre-migration external artifacts merged onto a migrated native Run
    for(const extArt of (run._migrated_artifacts || [])){
      const rawPath = String(extArt?.path || extArt?.ref || '');
      if(!rawPath || seenArtifacts.has(rawPath))continue;
      seenArtifacts.add(rawPath);
      const isUrl = /^https?:\/\//i.test(rawPath);
      artifactItems.push({label: extArt.label || rawPath, name: rawPath, href: isUrl ? rawPath : '', path: rawPath});
    }

    // Build curated rounds for Lens C
    const roundBuckets = new Map();
    const businessTasks = tasks
      .filter(t => !isFlowAgentTask(run, t))
      .map(t => {
        const att = byExec.get(t.execution_id) || (attemptsByTask.get(t.id) || []).at(-1);
        return {task: t, attempt: att, startedAt: att?.started_at || att?.created_at || t.created_at || 0};
      })
      .sort((a, b) => {
        const ta = a.startedAt || Infinity;
        const tb = b.startedAt || Infinity;
        return ta === tb ? 0 : (ta - tb);
      });

    for(const entry of businessTasks){
      const key = entry.task.spec?.round || `task:${entry.task.id}`;
      const label = entry.task.spec?.round || entry.task.spec?.ref || taskLabelFor(run, entry.task);
      if(!roundBuckets.has(key)){
        roundBuckets.set(key, {
          id: key, key, label, index: roundBuckets.size + 1,
          tasks: [], faults: [], cancellations: [], decisions: [],
          metrics: {}, metricValue: null, metricDelta: null,
          at: entry.startedAt, startedAt: entry.startedAt,
          hasCompletedResult: false, allCancelled: true, isActive: false,
        });
      }
      const bucket = roundBuckets.get(key);
      if(entry.startedAt > 0 && (!bucket.startedAt || entry.startedAt < bucket.startedAt)){
        bucket.startedAt = entry.startedAt;
      }
      bucket.tasks.push(entry);
      const t = entry.task, att = entry.attempt;
      if(t.status !== 'cancelled')bucket.allCancelled = false;
      if(['executing', 'waiting', 'ready', 'decision'].includes(t.status))bucket.isActive = true;
      if(t.status === 'completed')bucket.hasCompletedResult = true;
      if(['fault', 'stale'].includes(t.status) || att?.observation_error){
        bucket.faults.push({
          taskId: t.id, label: taskLabelFor(run, t),
          summary: att?.failure_summary || t.failure_summary || '执行失败',
        });
      }
      if(t.status === 'cancelled'){
        bucket.cancellations.push({
          taskId: t.id, label: taskLabelFor(run, t),
          reason: t.cancellation_reason || '未记录取消原因',
        });
      }
      for(const r of (att?.output_readout || [])){
        const num = toNumeric(r?.value);
        if(num !== null && r.label)bucket.metrics[r.label] = num;
      }
      const ts = att?.completed_at || att?.started_at || t.created_at || 0;
      if(ts > bucket.at)bucket.at = ts;
    }

    // Sort rounds chronologically (placing unexecuted rounds after started ones)
    // before attaching fallback decisions or aligning chart point labels
    const naturalRoundNum = lbl => {
      const m = /^R(\d+)$/i.exec(String(lbl || '').trim());
      return m ? Number(m[1]) : null;
    };
    const roundList = [...roundBuckets.values()];
    const originalRoundOrder = new Map(roundList.map((r, i) => [r, i]));
    roundList.sort((a, b) => {
      const ta = a.startedAt || a.at || Infinity;
      const tb = b.startedAt || b.at || Infinity;
      if(ta !== tb)return ta - tb;
      const na = naturalRoundNum(a.label);
      const nb = naturalRoundNum(b.label);
      if(na !== null && nb !== null && na !== nb)return na - nb;
      return (originalRoundOrder.get(a) ?? 0) - (originalRoundOrder.get(b) ?? 0);
    });
    roundList.forEach((r, i) => { r.index = i + 1; });

    // Attach $flow_agent decisions to their matching round (or latest prior round)
    for(const dec of flowDecisions){
      const match = roundList.find(r => dec.round && r.label === dec.round)
        || roundList.find(r => dec.sourceTaskId && r.tasks.some(x => x.task.id === dec.sourceTaskId))
        || roundList.at(-1);
      if(match)match.decisions.push(dec);
    }

    enrichSeriesPointLabels(seriesPool, roundList);
    const northStar = buildNorthStar(seriesPool, {...opts, scopeId: run.id});

    // Map primary metric values onto rounds (by matching readout key OR active primary series)
    if(northStar){
      const primaryKey = northStar.metricKey;
      const activeSeries = northStar.series.find(s => s.key === primaryKey || s.label === primaryKey) || northStar.series[0];
      for(const [idx, r] of roundList.entries()){
        if(isFiniteNum(r.metrics[primaryKey])){
          r.metricValue = r.metrics[primaryKey];
        }else if(activeSeries?.points?.length){
          const byLabel = activeSeries.points.find(p => p.label === r.label || p.label === r.key);
          if(byLabel)r.metricValue = byLabel.y;
          else if(roundList.length === activeSeries.points.length && activeSeries.points[idx]){
            r.metricValue = activeSeries.points[idx].y;
          }
        }
      }
    }
    classifyRounds(roundList, northStar);

    // Attach hot-update dividers onto rounds
    const hotUpdates = Array.isArray(run.hot_updates) ? run.hot_updates : [];
    const historicalContracts = run.historical_contracts && typeof run.historical_contracts === 'object'
      ? Object.entries(run.historical_contracts).map(([cid, meta]) => ({id: cid, ...meta}))
      : [];

    const tl = run.timeline || {};
    return {
      sourceKind: 'native_run',
      id: run.id,
      runId: run.id,
      timelineId: run.timeline_id || '',
      title: run.title || run.id,
      status: run.status || 'running',
      statusLabel: STATUS_TEXT[run.status] || run.status || '运行中',
      loopName: run.loop_definition?.name || run.loop_definition?.id || '',
      loopVersion: run.loop_definition?.version || '',
      owner: tl.owner || run.created_by || '',
      tags: Array.isArray(tl.tags) ? tl.tags : [],
      externalRef: tl.external_ref || null,
      subscription: tl.subscription || null,
      objective: run.settings?.objective || tl.objective || '',
      constraints: run.settings?.constraints || '',
      createdAt: run.created_at || 0,
      lastActivityAt: run.last_activity_at || run.created_at || 0,
      supersededBy: run.superseded_by || '',
      activeRunId: tl.active_run_id || run.id,
      mode,
      urgencyTone,
      hardFaults,
      softGates,
      observerRetries,
      attentionCount: hardFaults.length + softGates.length + observerRetries.length,
      northStar,
      charts: seriesPool,
      livePulse: {
        activeTasks: liveTasks,
        latestDecision: flowDecisions.at(-1) || null,
        steps: [],
        stepProgress: null,
        stage: '',
        headline: '',
        config: {},
        heartbeatTtlSeconds: null,
        stallDeadlineAt: null,
        canMigrateToLoop: false,
      },
      delivery: {
        reason: run.completion?.reason || (run.status === 'terminated' ? '运行已手动终止' : (run.superseded_by ? '已由新 Run 接续执行' : '')),
        at: run.completion?.at || run.last_activity_at || 0,
        hotUpdates,
        historicalContracts,
        artifacts: artifactItems,
        sourceHint: null,
        headline: flowDecisions.at(-1)?.conclusion || '',
        supersededBy: run.superseded_by || '',
        continuationRunId: (run.superseded_by && tl.active_run_id && tl.active_run_id !== run.id) ? tl.active_run_id : '',
      },
      rounds: roundList,
      flowDecisions,
      raw: run,
    };
  }

  function adaptExternalTopic(topic, opts){
    const nowSec = isFiniteNum(opts?.nowSec) ? opts.nowSec : (Date.now() / 1000);
    const st = topic.status || 'running';
    const ended = ENDED_STATUSES.has(st);
    const incidents = Array.isArray(topic.incidents) ? topic.incidents : [];
    const hardFaults = [];

    if(!ended && (incidents.length > 0 || ['failed', 'stalled', 'waiting_user'].includes(st))){
      const list = incidents.length ? incidents : [{
        summary: topic.headline || (st === 'stalled' ? '外部上报心跳超时，可能已中断或卡住。' : '外部工作流状态异常，需确认。'),
        excerpt: '',
      }];
      for(const [idx, inc] of list.entries()){
        hardFaults.push({
          id: `ext-inc:${idx}`,
          kind: st === 'stalled' ? 'stalled' : (st === 'waiting_user' ? 'waiting_user' : 'fault'),
          taskId: '',
          title: st === 'stalled' ? '心跳超时停滞' : (st === 'waiting_user' ? '外部任务等待确认' : (topic.stage ? `阶段 ${topic.stage} 异常` : '外部工作流异常')),
          round: topic.stage || '',
          summary: String(inc.summary || inc.message || topic.headline || '外部进程异常'),
          excerpt: String(inc.excerpt || ''),
          blastRadius: null,
          canRetry: false,
          retryLabel: '',
          isApproval: false,
          isWaitingUser: st === 'waiting_user',
          isStall: st === 'stalled',
          stallDeadlineAt: topic.stall_deadline_at ?? null,
        });
      }
    }

    const mode = ended ? 'completed' : (hardFaults.length > 0 ? 'needs_action' : 'healthy_running');
    const urgencyTone = mode === 'needs_action' ? 'danger' : 'none';
    const seriesPool = extractExternalSeries(topic);
    const scopeId = topic.timeline_id || topic.topic_id || '';
    const defaultMetric = topic.primary_metric && typeof topic.primary_metric === 'object' ? (topic.primary_metric.name || '') : '';
    const rawSteps = Array.isArray(topic.steps) ? topic.steps.filter(s => s && typeof s === 'object' && (s.id || s.label)) : [];
    const rawRounds = Array.isArray(topic.rounds) ? topic.rounds : [];
    enrichSeriesPointLabels(seriesPool, rawRounds.map(r => ({
      label: r?.label || r?.id || '',
      step: r?.step,
      metrics: r?.metrics && typeof r.metrics === 'object' ? r.metrics : {},
      hasCompletedResult: !['failed', 'fault', 'cancelled'].includes(r?.status),
      allCancelled: r?.status === 'cancelled',
    })));
    const northStar = buildNorthStar(seriesPool, {...opts, scopeId, defaultMetric});
    let prevCfg = {};
    const roundList = rawRounds.map((r, idx) => {
      const metrics = r?.metrics && typeof r.metrics === 'object' ? r.metrics : {};
      const cfg = r?.config && typeof r.config === 'object' ? r.config : {};
      const cfgDiff = [];
      for(const [k, v] of Object.entries(cfg)){
        if(idx > 0 && prevCfg[k] !== v)cfgDiff.push(`${k}: ${prevCfg[k] ?? '—'} → ${v}`);
      }
      prevCfg = {...prevCfg, ...cfg};
      const primaryVal = northStar ? toNumeric(metrics[northStar.metricKey]) : null;
      const isFault = ['failed', 'fault'].includes(r.status);
      const isCancelled = r.status === 'cancelled';
      return {
        id: String(r.id || `round-${idx + 1}`),
        key: String(r.id || `round-${idx + 1}`),
        label: String(r.label || r.id || `第 ${idx + 1} 轮`),
        index: idx + 1,
        stage: r.stage || '',
        status: r.status || 'completed',
        metrics,
        metricValue: primaryVal,
        metricDelta: null,
        config: cfg,
        configDiff: cfgDiff,
        summary: r.summary || '',
        decisions: [],
        tasks: [],
        faults: isFault ? [{label: r.stage || r.label || '外部步骤', summary: r.summary || '步骤失败'}] : [],
        cancellations: isCancelled ? [{label: r.label || '已取消', reason: r.summary || '已取消'}] : [],
        hasCompletedResult: !isFault && !isCancelled,
        allCancelled: isCancelled,
        isActive: r.status === 'running',
        at: toNumeric(r.at) || 0,
        startedAt: toNumeric(r.at) || 0,
      };
    });
    classifyRounds(roundList, northStar);

    const artifacts = (Array.isArray(topic.artifacts) ? topic.artifacts : []).map(a => {
      const rawPath = String(a.path || a.ref || '');
      const isUrl = /^https?:\/\//i.test(rawPath);
      return {label: a.label || rawPath, name: rawPath, href: isUrl ? rawPath : '', path: rawPath};
    });

    return {
      sourceKind: 'external_push',
      id: topic.timeline_id || topic.topic_id || '',
      runId: null,
      timelineId: topic.timeline_id || topic.topic_id || '',
      externalKey: topic.external_key || '',
      title: topic.title || topic.timeline?.title || topic.timeline_id || '',
      status: st,
      statusLabel: topic.status_label || STATUS_TEXT[st] || st,
      loopName: topic.stage ? `外部上报 · ${topic.stage}` : '外部上报',
      loopVersion: '',
      owner: topic.owner || topic.timeline?.owner || '',
      tags: Array.isArray(topic.tags) ? topic.tags : (topic.timeline?.tags || []),
      externalRef: topic.external_ref || topic.timeline?.external_ref || null,
      subscription: topic.subscription || null,
      objective: topic.objective || topic.timeline?.objective || '',
      constraints: topic.constraints || topic.timeline?.constraints || '',
      createdAt: toNumeric(topic.created_at) || 0,
      lastActivityAt: toNumeric(topic.last_activity_at) || 0,
      supersededBy: '',
      activeRunId: '',
      mode,
      urgencyTone,
      hardFaults,
      softGates: [],
      observerRetries: [],
      attentionCount: hardFaults.length,
      northStar,
      charts: seriesPool,
      livePulse: {
        activeTasks: [],
        latestDecision: null,
        steps: rawSteps,
        stepProgress: topic.step_progress || null,
        stage: topic.stage || '',
        headline: topic.headline || '',
        config: topic.config && typeof topic.config === 'object' ? topic.config : {},
        heartbeatTtlSeconds: topic.heartbeat_ttl_seconds ?? null,
        stallDeadlineAt: topic.stall_deadline_at ?? null,
        stallCountdown: formatCountdown(topic.stall_deadline_at, nowSec),
        canMigrateToLoop: Boolean(topic.can_migrate_to_loop !== false),
      },
      delivery: {
        reason: topic.headline || (ended ? '外部工作流已结束' : ''),
        at: toNumeric(topic.last_activity_at) || 0,
        hotUpdates: [],
        historicalContracts: [],
        artifacts,
        sourceHint: topic.source_hint && typeof topic.source_hint === 'object' ? topic.source_hint : null,
        headline: topic.headline || '',
        supersededBy: '',
        continuationRunId: '',
      },
      rounds: roundList,
      flowDecisions: [],
      raw: topic,
    };
  }

  function adaptRunToCockpit(source, opts = {}){
    if(!source || typeof source !== 'object')return null;
    const isExt = source.source_kind === 'external_push'
      || (!source.tasks && (source.topic_id || source.external_key || Array.isArray(source.steps)));
    return isExt ? adaptExternalTopic(source, opts) : adaptNativeRun(source, opts);
  }

  /* ---------- Shared Sub-Renderers ---------- */

  function normalizeStepStatus(raw){
    const k = String(raw || 'pending').trim().toLowerCase();
    return Object.hasOwn(STEP_META, k) ? k : 'pending';
  }

  function summarizeSteps(steps, stepProgress){
    const list = Array.isArray(steps) ? steps.filter(s => s && typeof s === 'object' && (s.id || s.label)) : [];
    if(stepProgress && Number(stepProgress.total_count) > 0){
      return {
        completed_count: Number(stepProgress.completed_count || 0),
        total_count: Number(stepProgress.total_count || 0),
        running_count: Number(stepProgress.running_count || 0),
        failed_count: Number(stepProgress.failed_count || 0),
        skipped_count: Number(stepProgress.skipped_count || 0),
        pending_count: Number(stepProgress.pending_count || 0),
        active_step: stepProgress.active_step || null,
        active_step_label: stepProgress.active_step_label || stepProgress.active_step || '',
      };
    }
    if(!list.length)return null;
    let completed = 0, running = 0, failed = 0, skipped = 0, pending = 0, active = null;
    for(const s of list){
      const st = normalizeStepStatus(s.status);
      if(st === 'completed')completed++;
      else if(st === 'running'){ running++; if(!active)active = s; }
      else if(st === 'failed'){ failed++; if(!active)active = s; }
      else if(st === 'skipped')skipped++;
      else pending++;
    }
    const total = completed + running + failed + skipped + pending;
    return total ? {
      completed_count: completed, total_count: total, running_count: running,
      failed_count: failed, skipped_count: skipped, pending_count: pending,
      active_step: active ? String(active.id || '') : null,
      active_step_label: active ? String(active.label || active.id || '') : '',
    } : null;
  }

  function renderCompactSparkline(spark){
    const vals = (spark?.values || []).map(toNumeric).filter(v => v !== null);
    if(vals.length < 2)return '';
    const w = 112, h = 34, pad = 4;
    const lo = Math.min(...vals), hi = Math.max(...vals), span = hi === lo ? 1 : (hi - lo);
    const pts = vals.map((v, i) => {
      const x = pad + (i / (vals.length - 1)) * (w - pad * 2);
      const y = h - pad - ((v - lo) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const last = pts[pts.length - 1].split(',');
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-label="${esc(spark.label || '趋势')}"><polyline fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" points="${pts.join(' ')}"/><circle cx="${last[0]}" cy="${last[1]}" r="3" fill="currentColor"/></svg>`;
  }

  function renderBlastChipsHTML(model, blast, labelPrefix){
    if(!blast || !blast.downstream.length)return '';
    const run = model.raw;
    const chips = blast.downstream.slice(0, 6).map(tid => {
      const t = run?.tasks?.[tid];
      const lbl = t ? taskLabelFor(run, t) : tid;
      return `<button type="button" class="cockpit-blast-chip" data-cockpit-focus-task="${esc(tid)}" data-cockpit-run-id="${esc(model.runId || '')}">${esc(lbl)} ↗</button>`;
    }).join('');
    const extra = blast.downstream.length > 6 ? `<span>+${blast.downstream.length - 6}</span>` : '';
    return `<div class="cockpit-blast-strip"><span>${esc(labelPrefix || '波及下游')}（${blast.downstream.length}）：</span>${chips}${extra}</div>`;
  }

  /* ---------- Top Lens Switcher Bar ---------- */

  function renderCockpitBar(model, state = {}){
    if(!model)return '';
    const utilityActive = Boolean(state.utilityTabActive);
    const lens = utilityActive ? '' : (['cockpit', 'topology', 'journal'].includes(state.lens) ? state.lens : 'cockpit');
    const attnBadge = model.attentionCount > 0
      ? `<span class="cockpit-lens-count ${model.urgencyTone === 'danger' ? 'is-danger' : 'is-warning'}">${model.attentionCount}</span>`
      : '';
    const roundBadge = model.rounds.length > 0
      ? `<span class="cockpit-lens-count">${model.rounds.length}</span>`
      : '';
    const stepBadge = model.sourceKind === 'external_push' && model.livePulse.steps.length > 0
      ? `<span class="cockpit-lens-count">${model.livePulse.steps.length}</span>`
      : '';

    const hotUpdates = model.delivery.hotUpdates || [];
    const lastHot = hotUpdates.at(-1);
    const hotPill = (hotUpdates.length || model.delivery.historicalContracts.length)
      ? `<span class="cockpit-meta-pill is-violet" title="本次运行中热更新过 Loop 版本">↻ ${esc(lastHot && lastHot.from_version && lastHot.to_version ? `${formatVersion(lastHot.from_version)} → ${formatVersion(lastHot.to_version)}` : '已热更新版本')}</span>`
      : '';

    const showExtRef = state.showExternalRef !== false;
    const extRefUrl = model.externalRef?.url || '';
    const extRefPill = showExtRef && /^https?:\/\//i.test(extRefUrl)
      ? `<a class="cockpit-meta-pill" href="${esc(extRefUrl)}" target="_blank" rel="noopener noreferrer">↗ ${esc(model.externalRef.label || model.externalRef.system || '外部链接')}</a>`
      : '';

    const showSub = state.showSubscription !== false && Boolean(model.timelineId);
    const sub = model.subscription || {};
    const subOn = typeof sub.subscribed === 'boolean' ? sub.subscribed : Boolean(sub.route && sub.route !== 'workspace');
    const subBtn = showSub
      ? `<button type="button" class="topic-subscribe-capsule ${subOn ? 'is-subscribed' : 'is-neutral'}" data-topic-subscribe="${esc(model.timelineId)}">${subOn ? `🔔 ${esc(sub.label || '已订阅')}` : '🔕 通知订阅'}</button>`
      : '';

    return `<div class="cockpit-bar" role="region" aria-label="视图切换">
      <div class="cockpit-lens-tabs" role="tablist" aria-label="驾驶舱视角">
        <button type="button" role="tab" class="cockpit-lens-btn ${lens === 'cockpit' ? 'is-active' : ''}" aria-selected="${lens === 'cockpit'}" data-cockpit-lens="cockpit">概览驾驶舱${attnBadge}</button>
        <button type="button" role="tab" class="cockpit-lens-btn ${lens === 'topology' ? 'is-active' : ''}" aria-selected="${lens === 'topology'}" data-cockpit-lens="topology">拓扑与波及面${stepBadge}</button>
        <button type="button" role="tab" class="cockpit-lens-btn ${lens === 'journal' ? 'is-active' : ''}" aria-selected="${lens === 'journal'}" data-cockpit-lens="journal">轨迹与决策日志${roundBadge}</button>
      </div>
      <div class="cockpit-bar-utils">${hotPill}${extRefPill}${subBtn}</div>
    </div>`;
  }

  /* ---------- Lens A+D: Default Adaptive Cockpit ---------- */

  function renderMetricTabsHTML(ns){
    if(ns.availableMetrics.length > 1){
      return `<div class="cockpit-ns-metrics" role="group" aria-label="切换核心指标">${ns.availableMetrics.slice(0, 6).map(m =>
        `<button type="button" class="cockpit-metric-tab ${m.key === ns.metricKey ? 'is-active' : ''}" data-cockpit-metric="${esc(m.key)}">${esc(m.label)}</button>`
      ).join('')}</div>`;
    }
    return `<span class="cockpit-eyebrow"><span class="cockpit-dot is-accent"></span>核心指标 · ${esc(ns.metricLabel)}</span>`;
  }

  function renderPolarityBtnHTML(model, ns){
    return `<button type="button" class="cockpit-polarity-btn" data-cockpit-flip-polarity="${esc(ns.metricKey)}" data-cockpit-flip-current="${ns.lowerBetter ? '1' : '0'}" data-cockpit-scope="${esc(model.id)}" title="点击切换指标优化方向">${ns.lowerBetter ? '↓ 低优' : '↑ 高优'}</button>`;
  }

  function renderNorthStarHTML(model){
    const ns = model.northStar;
    if(!ns)return ''; // Strict 0px when 0 numeric metrics
    const unitSuffix = ns.unit ? ` ${ns.unit}` : '';
    const metricTabs = renderMetricTabsHTML(ns);
    const polarityBtn = renderPolarityBtnHTML(model, ns);

    if(ns.singlePoint){
      // Single point: show ONLY 最新读数 (no fake Champion / delta)
      return `<section class="cockpit-card cockpit-northstar" aria-label="核心指标最新读数">
        <div class="cockpit-ns-toolbar">${metricTabs}${polarityBtn}</div>
        <div class="cockpit-ns-grid is-single">
          <div class="cockpit-ns-slot">
            <div class="cockpit-ns-label"><span>最新读数</span><span>${esc(formatPointLabel(ns.latest.label))}</span></div>
            <div class="cockpit-ns-value-row"><strong class="cockpit-ns-value">${esc(formatMetricValue(ns.latest.y) + unitSuffix)}</strong></div>
            <span class="cockpit-ns-foot">当前仅有 1 个采样点，累积 2 个及以上读数后自动对比最优值与走势。</span>
          </div>
        </div>
      </section>`;
    }

    const deltaFromBase = ns.champion.y - ns.baseline.y;
    const champImproved = ns.lowerBetter ? (deltaFromBase < -1e-12) : (deltaFromBase > 1e-12);
    const champDeltaHTML = Math.abs(deltaFromBase) > 1e-12
      ? `<span class="cockpit-delta-pill ${champImproved ? 'is-good' : 'is-flat'}">${esc(formatSignedDelta(deltaFromBase))} 较基线</span>`
      : '';
    const latestDeltaHTML = ns.regressed
      ? `<span class="cockpit-delta-pill is-regressed">⚠ 较最优回撤 ${esc(formatSignedDelta(ns.deltaFromChampion))}</span>`
      : `<span class="cockpit-delta-pill is-good">✓ 与当前最优持平</span>`;

    return `<section class="cockpit-card cockpit-northstar" aria-label="核心指标最优与最新对比">
      <div class="cockpit-ns-toolbar">${metricTabs}${polarityBtn}</div>
      <div class="cockpit-ns-grid">
        <div class="cockpit-ns-slot is-champion">
          <div class="cockpit-ns-label"><span>当前最优（Champion）</span><span>${esc(formatPointLabel(ns.champion.label))}</span></div>
          <div class="cockpit-ns-value-row">
            <strong class="cockpit-ns-value">${esc(formatMetricValue(ns.champion.y) + unitSuffix)}</strong>
            ${champDeltaHTML}
          </div>
          <span class="cockpit-ns-foot">基线 ${esc(formatMetricValue(ns.baseline.y) + unitSuffix)}（${esc(formatPointLabel(ns.baseline.label))}） · 共 ${ns.pointCount} 个采样点</span>
        </div>
        <div class="cockpit-ns-slot ${ns.regressed ? 'is-regressed' : ''}">
          <div class="cockpit-ns-label"><span>最新读数（Latest）</span><span>${esc(formatPointLabel(ns.latest.label))}</span></div>
          <div class="cockpit-ns-value-row">
            <strong class="cockpit-ns-value">${esc(formatMetricValue(ns.latest.y) + unitSuffix)}</strong>
            ${latestDeltaHTML}
          </div>
          <span class="cockpit-ns-foot">${ns.regressed ? '最新轮次逊于历史最优，建议检视最近决策与参数变化。' : '最新读数保持在当前最优水平。'}</span>
        </div>
        <div class="cockpit-ns-spark ${ns.regressed ? 'is-regressed' : ''}">
          ${renderCompactSparkline(ns.sparkline)}
          <button type="button" class="btn-ghost" data-cockpit-lens="journal">查看轨迹 →</button>
        </div>
      </div>
    </section>`;
  }

  function renderMode1TriageHTML(model){
    if(model.mode !== 'needs_action')return '';
    const blocks = [];
    let diagnosisMarked = false;

    for(const fault of model.hardFaults){
      const idAttr = !diagnosisMarked ? ' id="topic-diagnosis"' : '';
      diagnosisMarked = true;
      const kicker = fault.isStall
        ? `心跳超时停滞${fault.stallDeadlineAt ? ' · 截止 ' + formatShortTime(fault.stallDeadlineAt) : ''}`
        : (fault.isApproval ? '等待人工审批' : (fault.isWaitingUser ? '等待人工处理' : (fault.kind === 'observation_error' ? '监控采集异常' : (fault.isHookControl ? '通知与渠道待处理' : (fault.kind === 'session_recovery' ? 'Agent 会话待确认' : (fault.kind === 'decision' ? '等待 Agent 决策' : '执行异常'))))));
      const actions = [];
      if(model.sourceKind === 'native_run'){
        if(fault.isHookControl){
          actions.push(`<button type="button" class="primary" data-tab="hooks">查看通知与控制</button>`);
        }else if(fault.isApproval && fault.taskId){
          actions.push(`<button type="button" class="primary" data-cockpit-focus-task="${esc(fault.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">答复审批</button>`);
        }else if(fault.canRetry && fault.taskId){
          actions.push(`<button type="button" class="primary" data-cockpit-retry-task="${esc(fault.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">${esc(fault.retryLabel || '重试任务')}</button>`);
        }
        if(fault.agentExecId){
          actions.push(`<button type="button" data-agent-session="${esc(fault.agentExecId)}" data-agent-session-run="${esc(model.runId || '')}">打开会话</button>`);
        }
        if(fault.taskId){
          actions.push(`<button type="button" class="btn-ghost" data-cockpit-focus-task="${esc(fault.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">查看节点</button>`);
        }
      }else{
        if(model.livePulse.canMigrateToLoop && model.timelineId){
          actions.push(`<button type="button" class="primary l1-upgrade-btn" data-handoff-timeline="${esc(model.timelineId)}">✦ 复制迁移指令给 Agent</button>`);
        }
        if(model.timelineId && !ENDED_STATUSES.has(model.status)){
          actions.push(`<button type="button" class="btn-ghost" data-external-close="${esc(model.timelineId)}">标记结束</button>`);
        }
      }
      const cacheKey = model.runId && fault.taskId ? `${model.runId}::${fault.taskId}` : '';
      const cachedTail = fault.excerpt || (cacheKey && faultLogCache.get(cacheKey)) || '';
      const foldKey = `fault-log:${fault.id}`;
      let logFoldHTML = '';
      if(cachedTail){
        logFoldHTML = `<details class="cockpit-log-fold" data-cockpit-fold="${esc(foldKey)}"><summary>展开栈底日志摘录</summary><pre class="cockpit-log-pre">${esc(cachedTail)}</pre></details>`;
      }else if(fault.hasErrorTail && model.runId && fault.taskId){
        logFoldHTML = `<details class="cockpit-log-fold" data-cockpit-fold="${esc(foldKey)}" data-cockpit-fetch-log="${esc(fault.taskId)}" data-cockpit-run-id="${esc(model.runId)}"><summary>展开栈底日志摘录</summary><pre class="cockpit-log-pre" data-cockpit-log-body>展开后按需加载脱敏栈底日志…</pre></details>`;
      }
      blocks.push(`<article class="cockpit-alert-card is-danger"${idAttr}>
        <div class="cockpit-alert-top">
          <div class="cockpit-alert-title-group">
            <span class="cockpit-alert-kicker">● ${esc(kicker)}${fault.round ? ` · ${esc(fault.round)}` : ''}</span>
            <h3 class="cockpit-alert-title">${esc(fault.title)}</h3>
          </div>
          ${actions.length ? `<div class="cockpit-alert-actions">${actions.join('')}</div>` : ''}
        </div>
        <p class="cockpit-alert-summary is-mono">${esc(fault.summary)}</p>
        ${renderBlastChipsHTML(model, fault.blastRadius, '受阻下游')}
        ${logFoldHTML}
      </article>`);
    }

    for(const gate of model.softGates){
      const idAttr = !diagnosisMarked ? ' id="topic-diagnosis"' : '';
      diagnosisMarked = true;
      const isSoftGate = gate.action === 'soft_gate';
      const diffChips = gate.recipeDiff.length
        ? `<div class="cockpit-chip-row">${gate.recipeDiff.map(item => `<span class="cockpit-kv-chip">${esc(item)}</span>`).join('')}</div>`
        : '';
      const timerPart = isSoftGate
        ? (gate.isPaused
          ? ' · 倒计时已暂停'
          : (isFiniteNum(gate.expiresAt) ? ` · <span data-cockpit-countdown="${esc(gate.expiresAt)}" data-cockpit-countdown-prefix="自动放行 · ">自动放行</span>` : ' · 待人工放行'))
        : '';
      const kickerHTML = isSoftGate
        ? `⏳ 软门禁待确认${timerPart}${gate.ref ? ` · ${esc(gate.ref)}` : ''}`
        : `⏸ 人工确认门禁（无自动放行）${gate.ref ? ` · ${esc(gate.ref)}` : ''}`;
      const pauseBtn = isSoftGate
        ? `<button type="button" class="btn-ghost" data-cockpit-pause-run="${esc(model.runId || '')}" data-cockpit-pause-action="${gate.isPaused ? 'resume' : 'pause'}">${gate.isPaused ? '恢复 Run（继续倒计时）' : '暂停 Run（停止倒计时）'}</button>`
        : '';
      blocks.push(`<article class="cockpit-alert-card is-gate"${idAttr}>
        <div class="cockpit-alert-top">
          <div class="cockpit-alert-title-group">
            <span class="cockpit-alert-kicker">${kickerHTML}</span>
            <h3 class="cockpit-alert-title">拟启动：${esc(gate.title)}</h3>
          </div>
          <div class="cockpit-alert-actions">
            <button type="button" class="primary" data-cockpit-release-gate="${esc(gate.id)}" data-cockpit-run-id="${esc(model.runId || '')}">立即放行</button>
            <button type="button" data-cockpit-adjust-gate="${esc(gate.id)}" data-cockpit-gate-title="${esc(gate.title)}" data-cockpit-gate-diff="${esc(JSON.stringify(gate.recipeDiff || []))}" data-cockpit-run-id="${esc(model.runId || '')}">微调参数</button>
            ${pauseBtn}
          </div>
        </div>
        ${gate.whyPivoted ? `<p class="cockpit-alert-summary">执行依据：${esc(gate.whyPivoted)}</p>` : ''}
        ${diffChips}
        ${renderBlastChipsHTML(model, gate.blastRadius, '放行后将推进')}
      </article>`);
    }

    for(const retry of model.observerRetries){
      const idAttr = !diagnosisMarked ? ' id="topic-diagnosis"' : '';
      diagnosisMarked = true;
      const ratio = retry.limit ? `${retry.count} / ${retry.limit} 次` : `已失败 ${retry.count} 次`;
      const wakeSpan = isFiniteNum(retry.wakeAt)
        ? ` · <span data-cockpit-countdown="${esc(retry.wakeAt)}" data-cockpit-countdown-prefix="下次自动重试 ">等待自动重试</span>`
        : '';
      blocks.push(`<article class="cockpit-alert-card is-warning"${idAttr}>
        <div class="cockpit-alert-top">
          <div class="cockpit-alert-title-group">
            <span class="cockpit-alert-kicker">◐ 监控轮询退避重试中 · ${esc(ratio)}${wakeSpan}</span>
            <h3 class="cockpit-alert-title">${esc(retry.title)}${retry.round ? ` · ${esc(retry.round)}` : ''}</h3>
          </div>
          <div class="cockpit-alert-actions">
            <button type="button" class="primary" data-cockpit-retry-task="${esc(retry.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">立即重试监控</button>
            <button type="button" class="btn-ghost" data-cockpit-focus-task="${esc(retry.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">查看节点</button>
          </div>
        </div>
        <p class="cockpit-alert-summary is-mono">${esc(retry.summary)}</p>
        ${renderBlastChipsHTML(model, retry.blastRadius, '关联下游')}
      </article>`);
    }

    return blocks.length ? `<section class="cockpit-triage-deck" aria-label="待处理与介入事项">${blocks.join('')}</section>` : '';
  }

  function renderExternalStepRailCard(steps, stepProgress, selectedStepId = '', interactive = false){
    const list = Array.isArray(steps) ? steps.filter(s => s && typeof s === 'object' && (s.id || s.label)) : [];
    if(!list.length)return '';
    const prog = summarizeSteps(list, stepProgress);
    if(!prog || !prog.total_count)return '';
    const total = prog.total_count, done = prog.completed_count;
    const activeLabel = prog.active_step_label || prog.active_step || '';
    const activeCls = prog.failed_count > 0 ? 'is-failed' : (prog.running_count > 0 ? 'is-running' : (done + prog.skipped_count >= total ? 'is-completed' : 'is-pending'));
    const segPct = n => total > 0 ? ((n / total) * 100).toFixed(2) : '0';

    const itemsHTML = list.map((step, idx) => {
      const st = normalizeStepStatus(step.status);
      const meta = STEP_META[st];
      const label = String(step.label || step.id || '');
      const stepId = String(step.id || `step-${idx + 1}`);
      const summary = String(step.summary || '');
      const isSelected = interactive && selectedStepId === stepId;
      const showId = Boolean(step.id && label && step.id !== label);
      const inner = `<div class="ext-step-node-top">
        <span class="ext-step-icon" aria-hidden="true">${meta.icon}</span>
        <span class="ext-step-index">${idx + 1}</span>
        <span class="ext-step-state">${esc(meta.label)}</span>
      </div>
      <div class="ext-step-label">${esc(label)}</div>
      ${showId ? `<code class="ext-step-id">${esc(step.id)}</code>` : ''}
      ${summary ? `<p class="ext-step-summary">${esc(summary)}</p>` : ''}`;
      if(interactive){
        return `<li class="ext-step-node ${meta.cls} ${isSelected ? 'is-selected' : ''} cockpit-step-btn" data-cockpit-step="${esc(stepId)}" tabindex="0" role="button" aria-pressed="${isSelected}">${inner}</li>`;
      }
      return `<li class="ext-step-node ${meta.cls}" data-cockpit-step="${esc(stepId)}">${inner}</li>`;
    }).join('');

    return `<section class="ext-push-card ext-step-rail-card" aria-label="步骤进度轨道">
      <div class="ext-step-rail-head">
        <div class="ext-step-rail-title">
          <h3>步骤进度</h3>
          <span class="step-progress-pill ${activeCls}"><span class="step-pill-dot" aria-hidden="true"></span><span class="step-pill-text">${done}/${total}${activeLabel ? ' · ' + esc(activeLabel) : ''}</span></span>
          ${prog.skipped_count ? `<small class="muted">跳过 ${prog.skipped_count}</small>` : ''}
          ${prog.failed_count ? `<small class="ext-step-fail-note">失败 ${prog.failed_count}</small>` : ''}
        </div>
        <div class="ext-step-rail-track" aria-hidden="true">
          ${prog.completed_count ? `<span class="ext-step-seg is-completed" style="width:${segPct(prog.completed_count)}%"></span>` : ''}
          ${prog.running_count ? `<span class="ext-step-seg is-running" style="width:${segPct(prog.running_count)}%"></span>` : ''}
          ${prog.failed_count ? `<span class="ext-step-seg is-failed" style="width:${segPct(prog.failed_count)}%"></span>` : ''}
          ${prog.skipped_count ? `<span class="ext-step-seg is-skipped" style="width:${segPct(prog.skipped_count)}%"></span>` : ''}
        </div>
      </div>
      <ol class="ext-step-rail">${itemsHTML}</ol>
    </section>`;
  }

  function renderArtifactsCardHTML(model, heading = '交付产物'){
    const d = model.delivery;
    const artifacts = d.artifacts || [];
    const hintEntries = d.sourceHint ? Object.entries(d.sourceHint).filter(([, v]) => v) : [];
    if(!artifacts.length && !hintEntries.length)return '';
    return `<section class="cockpit-card" aria-label="${esc(heading)}与线索">
      <div class="cockpit-card-head">
        <h3>${esc(heading)}${artifacts.length ? `（${artifacts.length}）` : ''}</h3>
        <button type="button" class="btn-ghost" data-cockpit-lens="journal">查看轮次决策日志 →</button>
      </div>
      ${artifacts.length ? `<ul class="cockpit-artifact-list">${artifacts.map(a => {
        const isNativeLink = Boolean(!a.path && a.href);
        const copyBtn = isNativeLink
          ? `<button type="button" class="btn-ghost" data-cockpit-copy-url="${esc(a.href)}">复制链接</button>`
          : (a.path ? `<button type="button" class="btn-ghost" data-cockpit-copy="${esc(a.path)}">复制路径</button>` : '');
        return `<li class="cockpit-artifact-row">
          <div><strong>${esc(a.label)}</strong>${a.round ? ` <span class="cockpit-meta-pill">${esc(a.round)}</span>` : ''}${!a.href && a.path ? ` <code>${esc(a.path)}</code>` : ''}</div>
          <div class="cockpit-alert-actions">
            ${a.href ? `<a class="button" href="${esc(a.href)}" target="_blank" rel="noopener noreferrer">打开 ${esc(a.name || '产物')} ↗</a>` : ''}
            ${copyBtn}
          </div>
        </li>`;
      }).join('')}</ul>` : ''}
      ${hintEntries.length ? `<div class="cockpit-chip-row" style="margin-top:${artifacts.length ? '10px' : '0'}">${hintEntries.map(([k, v]) => `<span class="cockpit-kv-chip"><small>${esc(k)}</small>${esc(v)}</span>`).join('')}</div>` : ''}
    </section>`;
  }

  function renderMode2LivePulseHTML(model){
    if(model.mode === 'completed')return ''; // Strict 0px in Mode 3
    const parts = [];

    if(model.sourceKind === 'native_run'){
      const active = model.livePulse.activeTasks;
      const renderPulseCard = item => {
        const metaPrefix = [item.round, item.ref, item.boundedProgress?.label].filter(Boolean).join(' · ');
        const ageSpan = isFiniteNum(item.freshnessAt)
          ? `<span data-cockpit-age="${esc(item.freshnessAt)}" data-cockpit-age-prefix="更新于 ">最近活跃</span>`
          : '';
        const metaHTML = [metaPrefix ? esc(metaPrefix) : '', ageSpan].filter(Boolean).join(' · ') || '进行中';
        return `<article class="cockpit-pulse-item">
          <div class="cockpit-pulse-top">
            <strong class="cockpit-pulse-name">${esc(item.label)}</strong>
            <span class="badge ${esc(item.status)}">${esc(item.statusLabel)}</span>
          </div>
          ${item.boundedProgress ? `<div class="cockpit-pulse-bar" role="progressbar" aria-valuenow="${item.boundedProgress.percent}" aria-valuemin="0" aria-valuemax="100"><span style="width:${item.boundedProgress.percent}%"></span></div>` : ''}
          ${item.readouts.length ? `<div class="cockpit-chip-row">${item.readouts.map(r => `<span class="cockpit-kv-chip"><small>${esc(r.label)}</small>${esc(formatMetricValue(r.value))}${r.unit ? ' ' + esc(r.unit) : ''}</span>`).join('')}</div>` : ''}
          <div class="cockpit-pulse-meta">
            <span>${metaHTML}</span>
            <div class="cockpit-alert-actions">
              ${item.agentExecId ? `<button type="button" data-agent-session="${esc(item.agentExecId)}" data-agent-session-run="${esc(model.runId || '')}">${item.workerActive ? '打开会话' : '恢复会话'}</button>` : ''}
              <button type="button" class="btn-ghost" data-cockpit-focus-task="${esc(item.taskId)}" data-cockpit-run-id="${esc(model.runId || '')}">详情 ↗</button>
            </div>
          </div>
        </article>`;
      };

      if(active.length){
        const items = active.map(renderPulseCard).join('');
        if(model.mode === 'needs_action'){
          // Mode 1 attention restraint: dim healthy background work into a quiet collapsible 1-line ribbon
          const names = active.slice(0, 3).map(a => a.label).join('、') + (active.length > 3 ? ` 等 ${active.length} 项` : '');
          parts.push(`<details class="cockpit-bg-ribbon" data-cockpit-fold="bg-active">
            <summary><span><span class="cockpit-dot is-pulse" style="display:inline-block;margin-right:6px"></span>后台仍有 ${active.length} 个活动节点推进中：${esc(names)}</span><span>展开查看 ▾</span></summary>
            <div class="cockpit-bg-ribbon-body"><div class="cockpit-pulse-grid">${items}</div></div>
          </details>`);
        }else{
          parts.push(`<section class="cockpit-card" aria-label="实时运行脉搏">
            <div class="cockpit-card-head">
              <div><h2><span class="cockpit-dot is-pulse"></span>实时运行脉搏</h2><p class="cockpit-card-sub">当前有 ${active.length} 个活动节点推进中</p></div>
              <button type="button" class="btn-ghost" data-cockpit-lens="topology">查看拓扑与波及面 →</button>
            </div>
            <div class="cockpit-pulse-grid">${items}</div>
          </section>`);
        }
      }else if(model.mode === 'healthy_running'){
        const resumeBtn = model.status === 'paused' && model.runId
          ? `<button type="button" class="primary" data-cockpit-pause-run="${esc(model.runId)}" data-cockpit-pause-action="resume">▷ 恢复运行</button>`
          : '';
        parts.push(`<section class="cockpit-card" aria-label="运行状态摘要">
          <div class="cockpit-card-head">
            <div><h2><span class="cockpit-dot ${model.status === 'paused' ? 'is-warning' : 'is-success'}"></span>${esc(model.statusLabel)}</h2>
              <p class="cockpit-card-sub">${esc(model.objective || '当前暂无阻塞或异常，等待下一步触发或外部事件。')}</p>
            </div>
            <div class="cockpit-alert-actions">${resumeBtn}<button type="button" class="btn-ghost" data-cockpit-lens="topology">查看全部节点 →</button></div>
          </div>
        </section>`);
      }

      // Latest $flow_agent Decision Narrative (0px if none)
      const dec = model.livePulse.latestDecision;
      if(dec){
        parts.push(`<section class="cockpit-card cockpit-decision-card" aria-label="最近流程决策">
          <div class="cockpit-card-head">
            <div><h3>✦ 最近流程决策（$flow_agent）${dec.round ? ` · ${esc(dec.round)}` : ''}</h3>
              ${dec.at ? `<p class="cockpit-card-sub">${esc(formatShortTime(dec.at))}</p>` : ''}
            </div>
            <button type="button" class="btn-ghost" data-cockpit-lens="journal">完整决策日志 →</button>
          </div>
          <div class="cockpit-decision-body">
            ${dec.conclusion ? `<div><strong>结论：</strong>${esc(dec.conclusion)}</div>` : ''}
            ${dec.nextStep ? `<div class="cockpit-decision-next"><strong>下一步：</strong><span>${esc(dec.nextStep)}</span></div>` : ''}
            ${dec.rationale ? `<details class="cockpit-log-fold" data-cockpit-fold="decision-rationale"><summary>展开决策依据</summary><p class="cockpit-alert-summary" style="margin-top:6px">${esc(dec.rationale)}</p></details>` : ''}
          </div>
        </section>`);
      }
    }else{
      // External Push live pulse: Step Rail + headline/stage/config + nonterminal artifacts
      const rail = renderExternalStepRailCard(model.livePulse.steps, model.livePulse.stepProgress, '', false);
      if(rail)parts.push(rail);

      const cfgEntries = Object.entries(model.livePulse.config || {});
      const ttlMin = model.livePulse.heartbeatTtlSeconds ? Math.round(Number(model.livePulse.heartbeatTtlSeconds) / 60) : null;
      const stallSpan = isFiniteNum(model.livePulse.stallDeadlineAt)
        ? `<span data-cockpit-countdown="${esc(model.livePulse.stallDeadlineAt)}" data-cockpit-countdown-prefix=" · 剩余 "></span>`
        : '';
      const metaPills = [
        model.livePulse.stage ? `<span class="cockpit-kv-chip"><small>阶段</small>${esc(model.livePulse.stage)}</span>` : '',
        model.externalKey ? `<span class="cockpit-kv-chip">${esc(model.externalKey)}</span>` : '',
        ttlMin ? `<span class="cockpit-kv-chip"><small>心跳阈值</small>${ttlMin}m${stallSpan}</span>` : '',
        model.lastActivityAt ? `<span class="cockpit-kv-chip"><small>最近上报</small>${esc(formatShortTime(model.lastActivityAt))}</span>` : '',
      ].filter(Boolean).join('');

      const showHandoffInPulse = model.mode !== 'needs_action' && model.livePulse.canMigrateToLoop && model.timelineId;
      parts.push(`<section class="cockpit-card" aria-label="外部上报实时进展">
        <div class="cockpit-card-head">
          <div>
            <h2><span class="cockpit-dot ${model.mode === 'needs_action' ? 'is-danger' : 'is-pulse'}"></span>${esc(model.statusLabel)}${model.livePulse.stage ? ` · ${esc(model.livePulse.stage)}` : ''}</h2>
            ${model.livePulse.headline ? `<p class="cockpit-card-sub">${esc(model.livePulse.headline)}</p>` : ''}
          </div>
          ${showHandoffInPulse ? `<button type="button" class="btn-ghost l1-upgrade-btn" data-handoff-timeline="${esc(model.timelineId)}">✦ 迁移为原生 Loop</button>` : ''}
        </div>
        ${metaPills ? `<div class="cockpit-chip-row">${metaPills}</div>` : ''}
        ${cfgEntries.length ? `<div class="cockpit-chip-row" style="margin-top:10px">${cfgEntries.map(([k, v]) => `<span class="cockpit-kv-chip"><small>${esc(k)}</small>${esc(v)}</span>`).join('')}</div>` : ''}
      </section>`);

      const extArtifacts = renderArtifactsCardHTML(model, '已上报产物');
      if(extArtifacts)parts.push(extArtifacts);
    }

    return parts.join('');
  }

  function renderMode3DeliveryHTML(model){
    if(model.mode !== 'completed')return '';
    const d = model.delivery;
    const isTerminated = model.status === 'terminated';
    const hotUpdates = d.hotUpdates || [];
    const contracts = d.historicalContracts || [];

    const auditHTML = (hotUpdates.length || contracts.length) ? `<details class="cockpit-audit-drawer" data-cockpit-fold="hot-update-audit">
      <summary>版本热更新审计（${hotUpdates.length || contracts.length} 项记录）</summary>
      <ul class="cockpit-audit-list">
        ${hotUpdates.map(h => `<li>${h.at ? esc(formatShortTime(h.at)) + ' · ' : ''}版本更新 <strong>${esc(h.from_version ? formatVersion(h.from_version) : h.from_key)} → ${esc(h.to_version ? formatVersion(h.to_version) : h.to_key)}</strong></li>`).join('')}
        ${!hotUpdates.length ? contracts.map(c => `<li>历史契约快照：<code>${esc(c.node_id || c.id)}</code>${c.loop_version ? ` (${esc(formatVersion(c.loop_version))})` : ''}</li>`).join('') : ''}
      </ul>
    </details>` : '';

    const contLink = d.continuationRunId
      ? `<a class="button primary" href="#run/${encodeURIComponent(d.continuationRunId)}" data-route-link>查看接续 Run →</a>`
      : '';

    const banner = `<section class="cockpit-card cockpit-delivery-banner ${isTerminated ? 'is-terminated' : ''}" aria-label="交付结论">
      <div class="cockpit-card-head">
        <div>
          <h2><span class="cockpit-dot ${isTerminated ? '' : 'is-success'}"></span>${esc(model.statusLabel)}${d.at ? ` · ${esc(formatShortTime(d.at))}` : ''}</h2>
          ${model.objective ? `<p class="cockpit-card-sub">目标：${esc(model.objective)}</p>` : ''}
        </div>
        ${contLink}
      </div>
      ${d.reason ? `<p class="cockpit-delivery-reason">${esc(d.reason)}</p>` : ''}
      ${d.headline && d.headline !== d.reason ? `<p class="cockpit-card-sub" style="margin-top:8px">最终结论：${esc(d.headline)}</p>` : ''}
      ${auditHTML}
    </section>`;

    return banner + renderArtifactsCardHTML(model, '交付产物');
  }

  /* ---------- Lens B: Topology & Blast Radius / External Step Inspector ---------- */

  function resolveTaskHistory(){
    if(root.TaskHistory)return root.TaskHistory;
    if(typeof require==='function'){
      try{ return require('./task_history.js'); }catch(_){}
    }
    return null;
  }

  function graphNodeLabel(run, node){
    if(!node)return '';
    if(node.card){
      if(node.card.round)return node.card.round;
      const ref = node.card.members?.findLast?.(m => m.tasks?.spec?.ref)?.tasks?.spec?.ref;
      if(ref)return ref;
      const labels = [...new Set((node.card.members || []).map(m => taskLabelFor(run, m.tasks)).filter(Boolean))];
      return labels.join(' · ') || node.id;
    }
    return taskLabelFor(run, node.item?.tasks) || node.id;
  }

  function resolveBusinessTaskIdFor(run, taskId){
    if(!run?.tasks?.[taskId])return '';
    const seen = new Set();
    let cur = taskId;
    while(run.tasks[cur]?.origin?.flow_agent?.task_id && !seen.has(cur)){
      seen.add(cur);
      cur = run.tasks[cur].origin.flow_agent.task_id;
    }
    return run.tasks[cur] ? cur : '';
  }

  function renderTopologyLensHTML(model, state = {}){
    if(model.sourceKind === 'native_run'){
      const selectedId = state.selectedTask || '';
      const selectedGraphId = !selectedId ? (state.selectedGraphNode || '') : '';
      const run = model.raw;
      const focusedTask = selectedId ? run?.tasks?.[selectedId] : null;
      const resolvedTaskId = selectedId ? (resolveBusinessTaskIdFor(run, selectedId) || selectedId) : '';
      const TH = resolveTaskHistory();
      const business = TH && typeof TH.businessGraph === 'function' ? TH.businessGraph(run) : null;
      const graph = business && typeof TH.roundGraph === 'function'
        ? TH.roundGraph(business, state.expandedRounds instanceof Set ? state.expandedRounds : new Set(), resolvedTaskId || null, Boolean(state.filtered))
        : null;
      const missingCount = graph && typeof TH.missingUpstreamNodes === 'function'
        ? TH.missingUpstreamNodes(graph, business.links).size
        : 0;

      let summaryHTML = '<strong>任务拓扑与波及面</strong> · 点击任意节点或折叠轮次卡高亮完整上下游依赖链，点击「展开节点」查看轮次内部任务。';
      let chipsHTML = '';

      if(focusedTask){
        let upIds = [], downIds = [];
        if(business && TH && typeof TH.tracePath === 'function'){
          const trace = TH.tracePath(business, [resolvedTaskId], {includeRecovery: Boolean(state.showTaskOrigins)});
          upIds = [...trace.upstreamSet];
          downIds = [...trace.downstreamSet];
        }else{
          const blast = computeBlastRadius(run, selectedId);
          upIds = blast.upstream;
          downIds = blast.downstream;
        }
        const upSet = new Set(upIds), downSet = new Set(downIds);
        const biIds = upIds.filter(id => downSet.has(id));
        const upOnly = upIds.filter(id => !downSet.has(id));
        const downOnly = downIds.filter(id => !upSet.has(id));
        const taskChip = (tid, prefix, suffix) =>
          `<button type="button" class="cockpit-blast-chip" data-cockpit-focus-task="${esc(tid)}">${prefix}${esc(taskLabelFor(run, run?.tasks?.[tid]) || tid)}${suffix}</button>`;
        const displayTask = run?.tasks?.[resolvedTaskId] || focusedTask;
        summaryHTML = `<strong>当前聚焦：${esc(taskLabelFor(run, displayTask))}</strong> · 上游依赖 ${upIds.length} · 下游波及 ${downIds.length}`;
        chipsHTML = biIds.slice(0, 3).map(tid => taskChip(tid, '⇄ ', '')).join('')
          + upOnly.slice(0, 4).map(tid => taskChip(tid, '← ', '')).join('')
          + downOnly.slice(0, 4).map(tid => taskChip(tid, '', ' →')).join('');
      }else if(selectedGraphId && graph && typeof TH.tracePath === 'function'){
        const focusedNode = graph.nodes.find(n => n.id === selectedGraphId);
        if(focusedNode){
          const seedIds = focusedNode.card
            ? focusedNode.card.members.map(m => m.tasks.id)
            : [focusedNode.item.tasks.id];
          const trace = TH.tracePath(business, seedIds, {includeRecovery: Boolean(state.showTaskOrigins)});
          const peerNodes = set => graph.nodes.filter(n => n.id !== focusedNode.id && (n.card
            ? n.card.members.some(m => set.has(m.tasks.id))
            : set.has(n.item.tasks.id)));
          const upNodes = peerNodes(trace.upstreamSet);
          const downNodes = peerNodes(trace.downstreamSet);
          const upNodeIds = new Set(upNodes.map(n => n.id));
          const downNodeIds = new Set(downNodes.map(n => n.id));
          const biNodes = upNodes.filter(n => downNodeIds.has(n.id));
          const upOnlyNodes = upNodes.filter(n => !downNodeIds.has(n.id));
          const downOnlyNodes = downNodes.filter(n => !upNodeIds.has(n.id));
          const title = graphNodeLabel(run, focusedNode);
          const nodeChip = (peer, prefix, suffix) => peer.card
            ? `<button type="button" class="cockpit-blast-chip" data-cockpit-focus-graph-node="${esc(peer.id)}">${prefix}${esc(graphNodeLabel(run, peer))}${suffix}</button>`
            : `<button type="button" class="cockpit-blast-chip" data-cockpit-focus-task="${esc(peer.id)}">${prefix}${esc(graphNodeLabel(run, peer))}${suffix}</button>`;
          const expandBtn = focusedNode.card && !focusedNode.card.open
            ? `<button type="button" class="cockpit-blast-chip" data-cockpit-expand-round="${esc(focusedNode.card.key)}">展开本轮 ›</button>`
            : '';
          const clearBtn = `<button type="button" class="cockpit-blast-chip" data-cockpit-clear-focus="1">清除高亮</button>`;
          summaryHTML = `<strong>当前聚焦轮次：${esc(title)}</strong>（${seedIds.length} 个节点） · 上游依赖 ${upNodes.length} 组 · 下游波及 ${downNodes.length} 组`;
          chipsHTML = biNodes.slice(0, 3).map(n => nodeChip(n, '⇄ ', '')).join('')
            + upOnlyNodes.slice(0, 4).map(n => nodeChip(n, '← ', '')).join('')
            + downOnlyNodes.slice(0, 4).map(n => nodeChip(n, '', ' →')).join('')
            + expandBtn + clearBtn;
        }
      }

      return `<div class="cockpit-stage is-wide">
        <div class="cockpit-topology-banner" role="region" aria-label="拓扑与波及面说明">
          <div>${summaryHTML}</div>
          <div class="cockpit-topology-legend">
            <span><i class="cockpit-legend-swatch is-source"></i>上游来源</span>
            <span><i class="cockpit-legend-swatch is-target"></i>下游波及</span>
            ${missingCount ? `<span><i class="cockpit-legend-swatch is-missing"></i>未记录上游依赖（${missingCount}）</span>` : ''}
          </div>
          ${chipsHTML ? `<div class="cockpit-blast-strip" style="flex-basis:100%">${chipsHTML}</div>` : ''}
        </div>
      </div>`;
    }

    // External push: interactive Step Rail + Sticky Step Inspector (ZERO fake DAG)
    const steps = model.livePulse.steps || [];
    if(!steps.length){
      return `<div class="cockpit-stage"><section class="cockpit-card">
        <div class="cockpit-card-head">
          <div><h3>暂无步骤骨架</h3><p class="cockpit-card-sub">该外部工作流尚未上报 <code>steps</code> 骨架；你可以前往「轨迹与决策日志」查看各轮指标与配置，或移交 Agent 迁移为原生 Loop。</p></div>
          <button type="button" class="btn-ghost" data-cockpit-lens="journal">前往轨迹与决策日志 →</button>
        </div>
      </section></div>`;
    }

    const defaultStep = steps.find(s => normalizeStepStatus(s.status) === 'failed')
      || steps.find(s => normalizeStepStatus(s.status) === 'running')
      || steps.at(-1);
    const activeStepId = state.selectedStepId && steps.some(s => String(s.id || '') === state.selectedStepId)
      ? state.selectedStepId
      : String(defaultStep.id || 'step-1');
    const step = steps.find((s, i) => String(s.id || `step-${i + 1}`) === activeStepId) || steps[0];
    const st = normalizeStepStatus(step.status);
    const meta = STEP_META[st];
    const stepRounds = model.rounds.filter(r => r.stage && (r.stage === step.id || r.stage === step.label));
    const stepFaults = st === 'failed' ? model.hardFaults : [];

    return `<div class="cockpit-stage is-wide">
      <div class="cockpit-ext-topology">
        ${renderExternalStepRailCard(steps, model.livePulse.stepProgress, activeStepId, true)}
        <aside class="cockpit-step-inspector" aria-label="步骤详情检视">
          <div class="cockpit-card-head" style="margin-bottom:0">
            <div>
              <span class="cockpit-eyebrow">步骤检视 · ${esc(meta.label)}</span>
              <h3>${esc(step.label || step.id)}</h3>
            </div>
            <span class="badge ${esc(st)}">${esc(meta.label)}</span>
          </div>
          ${step.id && step.id !== step.label ? `<code>${esc(step.id)}</code>` : ''}
          ${step.summary ? `<p class="cockpit-alert-summary">${esc(step.summary)}</p>` : '<p class="cockpit-card-sub">该步骤暂无补充摘要。</p>'}
          ${stepFaults.map(f => `<div class="cockpit-alert-summary is-mono">${esc(f.summary)}</div>`).join('')}
          ${stepRounds.length ? `<div><span class="cockpit-eyebrow">关联轮次（${stepRounds.length}）</span><ul class="cockpit-audit-list">${stepRounds.map(r => `<li><strong>${esc(r.label)}</strong> · ${esc(r.summary || Object.entries(r.metrics || {}).map(([k, v]) => `${k}=${formatMetricValue(v)}`).join(' · ') || '已完成')}</li>`).join('')}</ul></div>` : ''}
          ${Object.keys(model.livePulse.config || {}).length ? `<div><span class="cockpit-eyebrow">当前配置快照</span><div class="cockpit-chip-row" style="margin-top:6px">${Object.entries(model.livePulse.config).map(([k, v]) => `<span class="cockpit-kv-chip"><small>${esc(k)}</small>${esc(v)}</span>`).join('')}</div></div>` : ''}
        </aside>
      </div>
    </div>`;
  }

  /* ---------- Lens C: Trajectory SVG + Curated Round Narrative ---------- */

  function findRoundForChartPoint(rounds, pt){
    if(!Array.isArray(rounds) || !rounds.length || !pt)return null;
    if(pt.taskId){
      const byTask = rounds.find(r => r.tasks?.some(x => x.task?.id === pt.taskId));
      if(byTask)return byTask;
    }
    if(pt.label){
      const byLabel = rounds.find(r => r.label === pt.label || r.key === pt.label || r.id === pt.label);
      if(byLabel)return byLabel;
    }
    return null;
  }

  function renderTrajectoryChartHTML(model, state = {}){
    const ns = model.northStar;
    const allLines = (model.charts || []).filter(s => s.points && s.points.length >= 2);
    if(!allLines.length || !ns || ns.pointCount < 2)return ''; // Strict 0px if <2 numeric points

    const primary = allLines.find(s => s.key === ns.metricKey || s.label === ns.metricKey) || allLines[0];
    // Only overlay series sharing the same declared chartName (never mix incompatible fallback readout scales)
    const lines = primary.chartName
      ? allLines.filter(s => s.chartName === primary.chartName)
      : [primary];

    const w = 680, h = 210, padL = 58, padR = 24, padT = 24, padB = 34;
    let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
    for(const line of lines){
      for(const pt of line.points){
        x0 = Math.min(x0, pt.x); x1 = Math.max(x1, pt.x);
        y0 = Math.min(y0, pt.y); y1 = Math.max(y1, pt.y);
      }
    }
    const padY = y1 === y0 ? Math.abs(y0 || 1) * 0.12 : (y1 - y0) * 0.1;
    const loY = y0 - padY, hiY = y1 + padY;
    const sx = v => padL + (x1 === x0 ? 0.5 : (v - x0) / (x1 - x0)) * (w - padL - padR);
    const sy = v => (h - padB) - (hiY === loY ? 0.5 : (v - loY) / (hiY - loY)) * (h - padT - padB);

    const baseY = sy(primary.points[0].y);
    const baselineLine = `<line class="cockpit-chart-baseline" x1="${padL}" y1="${baseY.toFixed(1)}" x2="${w - padR}" y2="${baseY.toFixed(1)}"/>
      <text x="${w - padR}" y="${Math.max(padT + 12, baseY - 5).toFixed(1)}" text-anchor="end" font-size="12">基线 ${esc(formatMetricValue(primary.points[0].y))}</text>`;

    // Map hot-update timestamps via real point timestamps OR matched round.startedAt; never fabricate midpoint
    const pointTimes = primary.points.map((pt, idx) => {
      if(isFiniteNum(pt.at) && pt.at > 0)return pt.at;
      const matched = findRoundForChartPoint(model.rounds, pt);
      if(matched && isFiniteNum(matched.startedAt) && matched.startedAt > 0)return matched.startedAt;
      if(model.rounds.length === primary.points.length && isFiniteNum(model.rounds[idx]?.startedAt) && model.rounds[idx].startedAt > 0){
        return model.rounds[idx].startedAt;
      }
      return null;
    });

    const hotDividers = (model.delivery.hotUpdates || []).map(hu => {
      if(!isFiniteNum(hu.at))return '';
      let xPos = null;
      const afterIdx = pointTimes.findIndex(ts => isFiniteNum(ts) && ts >= hu.at);
      if(afterIdx > 0 && isFiniteNum(pointTimes[afterIdx - 1])){
        xPos = (sx(primary.points[afterIdx - 1].x) + sx(primary.points[afterIdx].x)) / 2;
      }
      if(xPos === null)return '';
      const lbl = hu.from_version && hu.to_version ? `${formatVersion(hu.from_version)}→${formatVersion(hu.to_version)}` : '版本热更新';
      return `<line class="cockpit-chart-hotupdate" x1="${xPos.toFixed(1)}" y1="${padT}" x2="${xPos.toFixed(1)}" y2="${h - padB}"/>
        <text x="${Math.min(w - padR - 4, xPos + 4).toFixed(1)}" y="${padT + 12}" font-size="12">${esc(lbl)}</text>`;
    }).join('');

    const seriesMarks = lines.map((line, i) => {
      const color = CHART_COLORS[i % CHART_COLORS.length];
      const coords = line.points.map(pt => [sx(pt.x), sy(pt.y), pt]);
      const poly = coords.map(([cx, cy]) => `${cx.toFixed(1)},${cy.toFixed(1)}`).join(' ');
      const circles = coords.map(([cx, cy, pt]) => {
        const isChamp = line === primary && Math.abs(pt.y - ns.champion.y) < 1e-12 && pt.x === ns.champion.x;
        const matchedRound = findRoundForChartPoint(model.rounds, pt);
        const focusAttr = matchedRound ? ` data-cockpit-focus-round="${esc(matchedRound.key)}"` : '';
        return `${isChamp ? `<circle class="cockpit-chart-champion-ring" cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="7"/>` : ''}
          <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${isChamp ? 4.5 : 3.8}" data-chart-point data-chart-label="${esc(line.label)}" data-chart-position="${esc(formatPointLabel(pt.label))}" data-chart-value="${esc(formatMetricValue(pt.y))}"${focusAttr}/>`;
      }).join('');
      return `<g fill="${color}" data-chart-series="${i}">
        <polyline fill="none" stroke="${color}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" points="${poly}"/>
        ${circles}
      </g>`;
    }).join('');

    const midY = (y0 + y1) / 2;
    return `<section class="cockpit-card cockpit-chart-card" aria-label="核心指标演进轨迹">
      <div class="cockpit-card-head">
        <div>
          <h3>指标演进轨迹</h3>
          <p class="cockpit-card-sub">悬停或使用方向键查看精确读数，点击数据点聚焦对应轮次决策。</p>
        </div>
        ${renderPolarityBtnHTML(model, ns)}
      </div>
      ${ns.availableMetrics.length > 1 ? `<div class="cockpit-ns-toolbar">${renderMetricTabsHTML(ns)}</div>` : ''}
      <figure class="cockpit-trajectory-figure interactive-chart">
        <svg viewBox="0 0 ${w} ${h}" data-interactive-chart tabindex="0" role="group" aria-label="${esc(lines.map(s => s.label).join('、'))}演进轨迹">
          <line x1="${padL}" y1="${padT}" x2="${w - padR}" y2="${padT}" stroke="var(--chart-grid)"/>
          <line x1="${padL}" y1="${((padT + h - padB) / 2).toFixed(1)}" x2="${w - padR}" y2="${((padT + h - padB) / 2).toFixed(1)}" stroke="var(--chart-grid)"/>
          <line x1="${padL}" y1="${h - padB}" x2="${w - padR}" y2="${h - padB}" stroke="var(--chart-axis)"/>
          <g font-size="12">
            <text x="${padL - 8}" y="${padT + 4}" text-anchor="end" font-size="12">${esc(formatMetricValue(y1))}</text>
            <text x="${padL - 8}" y="${((padT + h - padB) / 2 + 4).toFixed(1)}" text-anchor="end" font-size="12">${esc(formatMetricValue(midY))}</text>
            <text x="${padL - 8}" y="${h - padB + 4}" text-anchor="end" font-size="12">${esc(formatMetricValue(y0))}</text>
            <text x="${padL}" y="${h - 10}" font-size="12">${esc(formatPointLabel(primary.points[0].label))}</text>
            <text x="${w - padR}" y="${h - 10}" text-anchor="end" font-size="12">${esc(formatPointLabel(primary.points[primary.points.length - 1].label))}</text>
          </g>
          ${baselineLine}
          ${hotDividers}
          ${seriesMarks}
        </svg>
        <output class="chart-tooltip" aria-live="polite" hidden><span class="sr-only" data-chart-description></span><span data-chart-reading></span><small data-chart-time aria-hidden="true"></small></output>
        <figcaption>
          ${lines.map((s, i) => `<span data-chart-legend="${i}" style="color:${CHART_COLORS[i % CHART_COLORS.length]}">● ${esc(s.label)}</span>`).join('')}
          <span>○ 最优值（Champion）：${esc(formatMetricValue(ns.champion.y))}（${esc(formatPointLabel(ns.champion.label))}）</span>
        </figcaption>
      </figure>
    </section>`;
  }

  function renderJournalRoundsHTML(model, state = {}){
    const rounds = model.rounds || [];
    if(!rounds.length){
      return `<section class="cockpit-card"><p class="cockpit-card-sub">尚未沉淀轮次或决策日志。</p></section>`;
    }
    const focusedKey = state.focusedRound || '';
    const outcomeLabels = {
      champion: '★ 当前最优',
      improved: '↑ 指标提升',
      non_improving: '未超越最优',
      baseline: '基线 / 已完成',
      engineering_fault: '🔧 工程故障',
      cancelled: '⊘ 已取消',
      active: '● 进行中',
    };
    const hotUpdates = model.delivery.hotUpdates || [];
    const insertedHot = new Set();
    const hotDividerHTML = hu => {
      const lbl = hu.from_version && hu.to_version ? `Loop 热更新 ${formatVersion(hu.from_version)} → ${formatVersion(hu.to_version)}` : 'Loop 版本热更新';
      return `<div class="cockpit-hot-divider"><span>↻ ${esc(lbl)}${hu.at ? ' · ' + esc(formatShortTime(hu.at)) : ''}</span></div>`;
    };

    const blocks = [];
    for(const r of rounds){
      for(const [hi, hu] of hotUpdates.entries()){
        if(!insertedHot.has(hi) && isFiniteNum(hu.at) && isFiniteNum(r.startedAt) && r.startedAt >= hu.at){
          insertedHot.add(hi);
          blocks.push(hotDividerHTML(hu));
        }
      }

      const isFocused = Boolean(focusedKey && (focusedKey === r.key || focusedKey === r.label));
      const metricsHTML = Object.entries(r.metrics || {}).map(([k, v]) =>
        `<span class="cockpit-kv-chip"><small>${esc(k)}</small>${esc(formatMetricValue(v))}</span>`
      ).join('');
      const deltaText = isFiniteNum(r.metricDelta) ? formatSignedDelta(r.metricDelta) : '';
      const decisionsHTML = (r.decisions || []).map(dec => `<div class="cockpit-decision-body" style="padding:10px 12px;border-radius:var(--r-md);background:var(--violet-soft);border:1px solid var(--violet-200)">
        <div><strong>✦ 流程决策：</strong>${esc(dec.conclusion || '已决策')}</div>
        ${dec.nextStep ? `<div><strong>下一步：</strong>${esc(dec.nextStep)}</div>` : ''}
        ${dec.rationale ? `<div class="cockpit-card-sub">依据：${esc(dec.rationale)}</div>` : ''}
      </div>`).join('');
      const faultsHTML = (r.faults || []).map(f => `<div class="cockpit-alert-summary is-mono">🔧 ${esc(f.label)}：${esc(f.summary)}</div>`).join('');
      const cancelsHTML = (r.cancellations || []).map(c => `<div class="cockpit-card-sub">⊘ ${esc(c.label)}：${esc(c.reason)}</div>`).join('');
      const cfgDiffHTML = (r.configDiff || []).length
        ? `<div class="cockpit-chip-row">${r.configDiff.map(d => `<span class="cockpit-kv-chip">${esc(d)}</span>`).join('')}</div>`
        : '';

      if(r.shouldCollapse){
        blocks.push(`<details class="cockpit-round-collapsed${isFocused ? ' is-focused' : ''}" data-cockpit-fold="round:${esc(r.key)}" data-cockpit-round="${esc(r.key)}"${isFocused ? ' open' : ''}>
          <summary>
            <span><strong>${esc(r.label)}</strong> · ${esc(outcomeLabels[r.outcome] || '')}${isFiniteNum(r.metricValue) ? ` · ${esc(formatMetricValue(r.metricValue))}${deltaText ? ` (${esc(deltaText)})` : ''}` : ''}</span>
            <span>${esc(r.decisions?.[0]?.conclusion || r.summary || '点击展开明细')} ▾</span>
          </summary>
          <div class="cockpit-round-collapsed-body">
            ${metricsHTML ? `<div class="cockpit-chip-row">${metricsHTML}</div>` : ''}
            ${cfgDiffHTML}
            ${r.summary ? `<p class="cockpit-alert-summary">${esc(r.summary)}</p>` : ''}
            ${faultsHTML}
            ${cancelsHTML}
            ${decisionsHTML}
          </div>
        </details>`);
      }else{
        blocks.push(`<article class="cockpit-round-card is-${esc(r.outcome)}${isFocused ? ' is-focused' : ''}" data-cockpit-round="${esc(r.key)}">
          <div class="cockpit-round-head">
            <div class="cockpit-round-title">
              <strong>${esc(r.label)}</strong>
              <span class="cockpit-outcome-pill is-${esc(r.outcome)}">${esc(outcomeLabels[r.outcome] || r.outcome)}</span>
              ${r.stage ? `<span class="cockpit-meta-pill">${esc(r.stage)}</span>` : ''}
              ${deltaText ? `<span class="cockpit-meta-pill">${esc(deltaText)}</span>` : ''}
            </div>
            ${r.at ? `<time class="cockpit-card-sub">${esc(formatShortTime(r.at))}</time>` : ''}
          </div>
          ${metricsHTML ? `<div class="cockpit-chip-row">${metricsHTML}</div>` : ''}
          ${cfgDiffHTML}
          ${r.summary ? `<p class="cockpit-alert-summary">${esc(r.summary)}</p>` : ''}
          ${faultsHTML}
          ${cancelsHTML}
          ${decisionsHTML}
        </article>`);
      }
    }

    // Emit any trailing hot-updates occurring after the last round started
    for(const [hi, hu] of hotUpdates.entries()){
      if(!insertedHot.has(hi))blocks.push(hotDividerHTML(hu));
    }

    return `<section class="cockpit-card" aria-label="轮次与决策日志">
      <div class="cockpit-card-head">
        <div><h3>轮次与决策日志（${rounds.length}）</h3><p class="cockpit-card-sub">自动保留最优、提升、工程故障与取消记录，按轮次串联决策依据。</p></div>
      </div>
      <div class="cockpit-rounds-stack">${blocks.join('')}</div>
    </section>`;
  }

  function renderCockpitView(model, state = {}){
    if(!model)return '';
    const lens = ['cockpit', 'topology', 'journal'].includes(state.lens) ? state.lens : 'cockpit';
    if(lens === 'topology')return renderTopologyLensHTML(model, state);
    if(lens === 'journal'){
      return `<div class="cockpit-stage">${renderTrajectoryChartHTML(model, state)}${renderJournalRoundsHTML(model, state)}</div>`;
    }
    // Default Lens A+D Adaptive Cockpit
    const parts = [
      renderMode1TriageHTML(model),
      renderNorthStarHTML(model),
      model.mode === 'completed' ? renderMode3DeliveryHTML(model) : renderMode2LivePulseHTML(model),
    ].filter(Boolean);
    return `<div class="cockpit-stage">${parts.join('')}</div>`;
  }

  function renderTopicWorkspace(source, opts = {}){
    const model = adaptRunToCockpit(source, opts);
    if(!model)return '';
    const state = {
      lens: opts.lens || 'cockpit',
      selectedStepId: opts.selectedStepId || '',
      selectedTask: opts.selectedTask || '',
      focusedRound: opts.focusedRound || '',
      showSubscription: opts.showSubscription === true,
      showExternalRef: opts.showExternalRef !== false,
    };
    return `<div class="cockpit-topic-shell" data-cockpit-source="${esc(model.sourceKind)}" data-cockpit-id="${esc(model.id)}">
      ${renderCockpitBar(model, state)}
      ${renderCockpitView(model, state)}
    </div>`;
  }

  /* ---------- Live In-Place Timers & State-Preserving DOM Patcher ---------- */

  function refreshLiveTimers(rootEl, nowSec){
    if(!rootEl || typeof rootEl.querySelectorAll !== 'function')return 0;
    const now = isFiniteNum(nowSec) ? nowSec : (Date.now() / 1000);
    let updated = 0;
    for(const el of rootEl.querySelectorAll('[data-cockpit-countdown]')){
      const ts = toNumeric(el.dataset?.cockpitCountdown);
      if(ts === null)continue;
      const prefix = el.dataset?.cockpitCountdownPrefix || '';
      const next = prefix + formatCountdown(ts, now);
      if(el.textContent !== next){ el.textContent = next; updated++; }
    }
    for(const el of rootEl.querySelectorAll('[data-cockpit-age]')){
      const ts = toNumeric(el.dataset?.cockpitAge);
      if(ts === null)continue;
      const prefix = el.dataset?.cockpitAgePrefix || '';
      const next = prefix + formatAge(ts, now);
      if(el.textContent !== next){ el.textContent = next; updated++; }
    }
    return updated;
  }

  function focusDescriptor(el){
    if(!el)return null;
    if(el.id)return {attr: 'id', val: el.id};
    const d = el.dataset || {};
    for(const [prop, attr] of [
      ['cockpitLens', 'data-cockpit-lens'],
      ['cockpitMetric', 'data-cockpit-metric'],
      ['cockpitStep', 'data-cockpit-step'],
      ['cockpitFocusTask', 'data-cockpit-focus-task'],
      ['cockpitFocusGraphNode', 'data-cockpit-focus-graph-node'],
      ['cockpitExpandRound', 'data-cockpit-expand-round'],
      ['cockpitClearFocus', 'data-cockpit-clear-focus'],
      ['cockpitFocusRound', 'data-cockpit-focus-round'],
      ['cockpitReleaseGate', 'data-cockpit-release-gate'],
      ['cockpitAdjustGate', 'data-cockpit-adjust-gate'],
      ['cockpitRetryTask', 'data-cockpit-retry-task'],
      ['cockpitFlipPolarity', 'data-cockpit-flip-polarity'],
      ['topicSubscribe', 'data-topic-subscribe'],
    ]){
      if(d[prop])return {attr, val: d[prop]};
    }
    const summaryFold = el.tagName === 'SUMMARY' ? el.parentElement?.dataset?.cockpitFold : '';
    if(summaryFold)return {foldSummary: summaryFold};
    return null;
  }

  function restoreFocus(container, desc){
    if(!desc || typeof container?.querySelector !== 'function')return;
    let target = null;
    const escAttr = v => String(v).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
    if(desc.foldSummary){
      target = container.querySelector(`details[data-cockpit-fold="${escAttr(desc.foldSummary)}"] > summary`);
    }else if(desc.attr && desc.val){
      target = container.querySelector(`[${desc.attr}="${escAttr(desc.val)}"]`);
    }
    if(target && typeof target.focus === 'function'){
      try{ target.focus({preventScroll: true}); }catch(_){ target.focus(); }
    }
  }

  function patchDOM(container, nextHtml, {preserveSelection = false, nowSec} = {}){
    if(!container)return false;
    if(container.lastMarkup === nextHtml){
      refreshLiveTimers(container, nowSec);
      return false;
    }
    if(preserveSelection && typeof root.hasTextSelection === 'function' && root.hasTextSelection(container)){
      refreshLiveTimers(container, nowSec);
      return false;
    }
    const active = typeof document !== 'undefined' ? document.activeElement : null;
    const savedFocus = (active && typeof container.contains === 'function' && container.contains(active))
      ? focusDescriptor(active)
      : null;
    const openFolds = new Set();
    if(typeof container.querySelectorAll === 'function'){
      for(const det of container.querySelectorAll('details[data-cockpit-fold][open]')){
        openFolds.add(det.dataset.cockpitFold);
      }
    }
    const railScrolls = [];
    if(typeof container.querySelectorAll === 'function'){
      for(const rail of container.querySelectorAll('.ext-step-rail')){
        railScrolls.push(rail.scrollLeft || 0);
      }
    }
    container.innerHTML = nextHtml;
    container.lastMarkup = nextHtml;
    if(openFolds.size && typeof container.querySelectorAll === 'function'){
      for(const det of container.querySelectorAll('details[data-cockpit-fold]')){
        if(openFolds.has(det.dataset.cockpitFold)){
          det.open = true;
          if(det.dataset.cockpitFetchLog){
            const cacheKey = `${det.dataset.cockpitRunId || ''}::${det.dataset.cockpitFetchLog}`;
            const pre = det.querySelector?.('[data-cockpit-log-body]');
            if(pre && faultLogCache.has(cacheKey))pre.textContent = faultLogCache.get(cacheKey);
          }
        }
      }
    }
    if(railScrolls.length && typeof container.querySelectorAll === 'function'){
      let i = 0;
      for(const rail of container.querySelectorAll('.ext-step-rail')){
        if(i < railScrolls.length && railScrolls[i])rail.scrollLeft = railScrolls[i];
        i++;
      }
    }
    restoreFocus(container, savedFocus);
    refreshLiveTimers(container, nowSec);
    return true;
  }

  /* ---------- Soft-Gate Lightweight Parameter Adjust Dialog ---------- */

  function ensureGateDialog(){
    if(typeof document === 'undefined' || !document.body)return null;
    let dlg = document.getElementById('cockpit-gate-adjust-dialog');
    if(dlg)return dlg;
    dlg = document.createElement('dialog');
    dlg.id = 'cockpit-gate-adjust-dialog';
    dlg.className = 'timeline-transfer-dialog cockpit-gate-dialog';
    dlg.innerHTML = `<form id="cockpit-gate-adjust-form">
      <div class="dialog-heading"><h2 id="cockpit-gate-adjust-title">微调门禁参数</h2><button type="button" class="close-dialog" aria-label="关闭">×</button></div>
      <p class="timeline-transfer-intro">输入 JSON 对象或每行 <code>key=value</code> 覆盖参数。提交后立即生效，可选择保存并保持等待，或直接放行。</p>
      <div id="cockpit-gate-ref-box" class="cockpit-gate-ref-box" hidden>
        <span class="cockpit-eyebrow">当前参考配置（只读）</span>
        <div id="cockpit-gate-ref-chips" class="cockpit-chip-row"></div>
      </div>
      <input type="hidden" id="cockpit-gate-run-id"><input type="hidden" id="cockpit-gate-firing-id">
      <label for="cockpit-gate-params">覆盖参数（JSON 或 key=value）</label>
      <textarea id="cockpit-gate-params" rows="5" placeholder="max_workers=4&#10;retries=2"></textarea>
      <label style="display:flex;gap:8px;align-items:center;margin-top:10px"><input type="checkbox" id="cockpit-gate-release" checked><span>保存参数后立即放行</span></label>
      <p id="cockpit-gate-error" class="cockpit-gate-error" role="alert" hidden></p>
      <div class="timeline-transfer-actions"><button type="button" class="close-dialog">取消</button><button type="submit" class="primary">确认提交</button></div>
    </form>`;
    document.body.append(dlg);
    return dlg;
  }

  function parseGateParameters(rawText){
    const text = String(rawText || '').trim();
    if(!text)return {};
    if(text.startsWith('{')){
      const parsed = JSON.parse(text);
      if(!parsed || typeof parsed !== 'object' || Array.isArray(parsed))throw new Error('JSON 必须是键值对象');
      return parsed;
    }
    const out = {};
    for(const line of text.split(/\r?\n/)){
      const trimmed = line.trim();
      if(!trimmed)continue;
      const eq = trimmed.indexOf('=');
      if(eq <= 0)throw new Error(`无法解析参数行：${trimmed}（请使用 key=value 或 JSON）`);
      const k = trimmed.slice(0, eq).trim();
      const rawV = trimmed.slice(eq + 1).trim();
      if(rawV === 'true')out[k] = true;
      else if(rawV === 'false')out[k] = false;
      else if(/^-?\d+(\.\d+)?([eE][+-]?\d+)?$/.test(rawV))out[k] = Number(rawV);
      else out[k] = rawV;
    }
    return out;
  }

  function validateGateSubmission(rawText, release){
    const params = parseGateParameters(rawText);
    if(!release && Object.keys(params).length === 0){
      throw new Error('请至少输入一项要覆盖的参数，或勾选“保存参数后立即放行”。');
    }
    return params;
  }

  /* ---------- Idempotent Root-Scoped Event Delegation ---------- */

  function bindCockpit(rootEl, handlers = {}){
    if(!rootEl)return false;
    rootEl.__cockpitHandlers = handlers;
    if(rootEl.__cockpitBound)return false;
    rootEl.__cockpitBound = true;

    const getHandlers = () => rootEl.__cockpitHandlers || {};
    const runSafely = fn => {
      if(typeof root.safely === 'function')return root.safely(fn);
      return Promise.resolve().then(fn).catch(err => {
        if(typeof root.toast === 'function')root.toast(err?.message || String(err));
      });
    };

    rootEl.addEventListener('click', event => runSafely(async () => {
      const h = getHandlers();
      const target = event.target?.closest?.('[data-cockpit-lens],[data-cockpit-metric],[data-cockpit-flip-polarity],[data-cockpit-focus-task],[data-cockpit-focus-graph-node],[data-cockpit-expand-round],[data-cockpit-clear-focus],[data-cockpit-focus-round],[data-cockpit-step],[data-cockpit-release-gate],[data-cockpit-adjust-gate],[data-cockpit-pause-run],[data-cockpit-retry-task],[data-cockpit-copy],[data-cockpit-copy-url]');
      if(!target)return;
      const d = target.dataset || {};

      if(d.cockpitLens){
        if(typeof h.onLensChange === 'function')h.onLensChange(d.cockpitLens);
        return;
      }
      if(d.cockpitMetric){
        if(typeof h.onMetricChange === 'function')h.onMetricChange(d.cockpitMetric);
        return;
      }
      if(d.cockpitFlipPolarity){
        if(typeof h.onFlipPolarity === 'function'){
          const curLower = d.cockpitFlipCurrent === '1';
          h.onFlipPolarity(d.cockpitFlipPolarity, curLower, d.cockpitScope || '');
        }
        return;
      }
      if(d.cockpitFocusTask){
        if(typeof h.onFocusTask === 'function')h.onFocusTask(d.cockpitFocusTask, d.cockpitRunId || '');
        return;
      }
      if(d.cockpitFocusGraphNode){
        if(typeof h.onFocusGraphNode === 'function')h.onFocusGraphNode(d.cockpitFocusGraphNode);
        return;
      }
      if(d.cockpitExpandRound){
        if(typeof h.onExpandRound === 'function')h.onExpandRound(d.cockpitExpandRound);
        return;
      }
      if(d.cockpitClearFocus){
        if(typeof h.onClearTopologyFocus === 'function')h.onClearTopologyFocus();
        return;
      }
      if(d.cockpitFocusRound){
        if(typeof h.onFocusRound === 'function')h.onFocusRound(d.cockpitFocusRound);
        return;
      }
      if(d.cockpitStep){
        if(typeof h.onSelectStep === 'function')h.onSelectStep(d.cockpitStep);
        return;
      }
      if(d.cockpitReleaseGate){
        const runId = d.cockpitRunId || h.getRunId?.() || '';
        if(!runId || target.disabled)return;
        target.disabled = true;
        try{
          if(typeof h.onReleaseGate === 'function'){
            await h.onReleaseGate(runId, d.cockpitReleaseGate);
          }else if(typeof root.api === 'function'){
            await root.api(`runs/${encodeURIComponent(runId)}/command`, {action: 'release_gate', hook_firing: d.cockpitReleaseGate});
            if(typeof root.toast === 'function')root.toast('门禁已放行');
            if(typeof h.onMutated === 'function')await h.onMutated();
          }
        }finally{ target.disabled = false; }
        return;
      }
      if(d.cockpitPauseRun){
        const runId = d.cockpitPauseRun;
        if(!runId || target.disabled)return;
        const action = d.cockpitPauseAction === 'resume' ? 'resume' : 'pause';
        target.disabled = true;
        try{
          if(typeof h.onPauseRun === 'function'){
            await h.onPauseRun(runId, action);
          }else if(typeof root.api === 'function'){
            await root.api(`runs/${encodeURIComponent(runId)}/command`, {action});
            if(typeof root.toast === 'function')root.toast(action === 'pause' ? '已暂停 Run' : '已恢复推进');
            if(typeof h.onMutated === 'function')await h.onMutated();
          }
        }finally{ target.disabled = false; }
        return;
      }
      if(d.cockpitAdjustGate){
        const runId = d.cockpitRunId || h.getRunId?.() || '';
        const dlg = ensureGateDialog();
        if(!dlg || !runId)return;
        dlg.querySelector('#cockpit-gate-adjust-title').textContent = '微调参数 · ' + (d.cockpitGateTitle || d.cockpitAdjustGate);
        dlg.querySelector('#cockpit-gate-run-id').value = runId;
        dlg.querySelector('#cockpit-gate-firing-id').value = d.cockpitAdjustGate;
        dlg.querySelector('#cockpit-gate-params').value = '';
        dlg.querySelector('#cockpit-gate-release').checked = true;
        dlg.querySelector('#cockpit-gate-error').hidden = true;
        let refList = [];
        try{ refList = JSON.parse(d.cockpitGateDiff || '[]'); }catch(_){ refList = []; }
        const refBox = dlg.querySelector('#cockpit-gate-ref-box');
        const refChips = dlg.querySelector('#cockpit-gate-ref-chips');
        if(refBox && refChips){
          refBox.hidden = !Array.isArray(refList) || !refList.length;
          refChips.innerHTML = Array.isArray(refList) ? refList.map(x => `<span class="cockpit-kv-chip">${esc(x)}</span>`).join('') : '';
        }
        dlg.__onMutated = h.onMutated;
        if(!dlg.__cockpitFormBound){
          dlg.__cockpitFormBound = true;
          dlg.querySelector('#cockpit-gate-adjust-form').addEventListener('submit', e => {
            e.preventDefault();
            runSafely(async () => {
              const errEl = dlg.querySelector('#cockpit-gate-error');
              const submitBtn = dlg.querySelector('button[type="submit"]');
              errEl.hidden = true;
              try{
                const release = dlg.querySelector('#cockpit-gate-release').checked;
                const params = validateGateSubmission(dlg.querySelector('#cockpit-gate-params').value, release);
                const rId = dlg.querySelector('#cockpit-gate-run-id').value;
                const firingId = dlg.querySelector('#cockpit-gate-firing-id').value;
                if(submitBtn)submitBtn.disabled = true;
                try{
                  if(typeof root.api === 'function'){
                    await root.api(`runs/${encodeURIComponent(rId)}/command`, {
                      action: release ? 'release_gate' : 'adjust_gate',
                      hook_firing: firingId,
                      ...(Object.keys(params).length ? {parameters: params} : {}),
                    });
                  }
                }finally{ if(submitBtn)submitBtn.disabled = false; }
                dlg.close();
                if(typeof root.toast === 'function')root.toast(release ? '参数已更新并放行' : '门禁参数已更新');
                if(typeof dlg.__onMutated === 'function')await dlg.__onMutated();
              }catch(err){
                errEl.textContent = err?.message || String(err);
                errEl.hidden = false;
              }
            });
          });
        }
        if(!dlg.open)dlg.showModal();
        return;
      }
      if(d.cockpitRetryTask){
        if(typeof h.onRetryTask === 'function'){
          await h.onRetryTask(d.cockpitRetryTask, d.cockpitRunId || '');
        }else if(typeof root.openTaskEdit === 'function'){
          root.openTaskEdit('retry', d.cockpitRetryTask);
        }
        return;
      }
      if(d.cockpitCopyUrl){
        const rawHref = d.cockpitCopyUrl;
        const resolved = (typeof location !== 'undefined' && location?.origin && rawHref.startsWith('/'))
          ? location.origin + rawHref
          : rawHref;
        if(typeof root.copyWithFeedback === 'function'){
          await root.copyWithFeedback(target, resolved, '链接已复制到剪贴板', '复制失败，请手动复制');
        }else{
          const ok = typeof root.copyTextReliable === 'function' ? await root.copyTextReliable(resolved) : false;
          if(typeof root.toast === 'function')root.toast(ok ? '链接已复制到剪贴板' : '复制失败，请手动复制');
        }
        return;
      }
      if(d.cockpitCopy){
        if(typeof root.copyWithFeedback === 'function'){
          await root.copyWithFeedback(target, d.cockpitCopy, '已复制到剪贴板', '复制失败，请手动复制');
        }else{
          const ok = typeof root.copyTextReliable === 'function' ? await root.copyTextReliable(d.cockpitCopy) : false;
          if(typeof root.toast === 'function')root.toast(ok ? '已复制到剪贴板' : '复制失败，请手动复制');
        }
      }
    }));

    // Lazy-fetch redacted error_tail when Mode 1 fault log foldout opens
    rootEl.addEventListener('toggle', event => {
      const det = event.target;
      if(!det?.open || !det.dataset?.cockpitFetchLog)return;
      const taskId = det.dataset.cockpitFetchLog;
      const runId = det.dataset.cockpitRunId || getHandlers().getRunId?.() || '';
      if(!runId || !taskId)return;
      const cacheKey = `${runId}::${taskId}`;
      const pre = det.querySelector('[data-cockpit-log-body]');
      if(!pre)return;
      if(faultLogCache.has(cacheKey)){
        pre.textContent = faultLogCache.get(cacheKey);
        return;
      }
      if(det.dataset.cockpitFetching === '1')return;
      det.dataset.cockpitFetching = '1';
      pre.textContent = '正在加载脱敏栈底日志…';
      runSafely(async () => {
        try{
          if(typeof root.api !== 'function')return;
          const ws = await root.api(`runs/${encodeURIComponent(runId)}?view=workspace&tab=task-history&task=${encodeURIComponent(taskId)}`);
          const exec = (ws?.executions || []).findLast?.(e => e.task_id === taskId && e.error_tail)
            || (ws?.executions || []).filter(e => e.task_id === taskId && e.error_tail).slice(-1)[0];
          const text = exec?.error_tail || '暂无更多栈底日志。';
          faultLogCache.set(cacheKey, text);
          pre.textContent = text;
        }catch(err){
          pre.textContent = '加载失败：' + (err?.message || String(err));
        }finally{
          delete det.dataset.cockpitFetching;
        }
      });
    }, true);

    rootEl.addEventListener('keydown', event => {
      if(event.key !== 'Enter' && event.key !== ' ')return;
      const stepEl = event.target?.closest?.('[data-cockpit-step]');
      if(!stepEl)return;
      event.preventDefault();
      const h = getHandlers();
      if(typeof h.onSelectStep === 'function')h.onSelectStep(stepEl.dataset.cockpitStep);
    });

    return true;
  }

  const api = {
    formatVersion,
    formatPointLabel,
    isLowerBetterMetric,
    activeRunTasks,
    computeBlastRadius,
    adaptRunToCockpit,
    renderCockpitBar,
    renderCockpitView,
    renderTopicWorkspace,
    renderExternalStepRailCard,
    refreshLiveTimers,
    patchDOM,
    parseGateParameters,
    validateGateSubmission,
    bindCockpit,
  };
  if(typeof module !== 'undefined' && module.exports)module.exports = api;
  else root.RunCockpit = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
