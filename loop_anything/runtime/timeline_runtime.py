"""Programmable Timeline v2: advance existing Tasks and accept their results.

The module contains no application names, simulated outcomes or domain policies.
"""
import copy
from loop_anything.runtime.agent_prompt import task_context, mask_prompt
import json
import re
import sqlite3
import time
import math
from loop_anything.paths import platform_skill_directory
from loop_anything.runtime import recovery, recovery_guardian
from loop_anything.runtime.lifecycle import (TERMINAL, definition as lifecycle_definition,
                                           is_passive_external, monitor_ended,
                                           revoke_execution_token, wait_values)
from loop_anything.runtime.model import digest
from loop_anything.runtime.timeline_model import (SEMANTIC_FIELDS, ENDING_FIELDS, check_task, settings_defaults,
                            validate_settings, validate_result, validate_fallback)
from loop_anything.runtime import timelines
from loop_anything.runtime.timelines import completed_counts
from loop_anything.runtime.model import Conflict, Invalid, contract, path
from loop_anything.runtime.store import Store, uid
from loop_anything.runtime.host_runtime import run_command, CommandNotStopped, CommandStartError
from loop_anything.runtime.checks import check_assertions, evaluate
from loop_anything.runtime.implementations import selected, choose, validate_bindings, check_parameters, check_selection
from loop_anything.runtime.timeline_plan import add_task
from loop_anything.runtime.task_scope import owner_for, scope_for, scope_available, require_scope, attach_tasks, contains
from loop_anything.interfaces.agent_tasks import (node_for, acquire_in_run, require_owner,
                          guard_write, release_in_run, task_list, agent_calls)

from loop_anything.runtime.notifications import (enqueue, sender_for, validate_notice,
                                               NotificationConfigurationError, waiting_configuration)

PENDING = {'planned', 'ready', 'blocked', 'held'}
IN_FLIGHT = {'executing', 'decision', 'approval', 'waiting'}
END = {'completed', 'cancelled', 'stale', 'skipped'}

MAX_EPHEMERAL_REPORTS = 64

_PRE_BURN_GATE_KEYS = {'enabled', 'seconds', 'nodes', 'tasks', 'gate_label', 'why_pivoted', 'rationale', 'recipe_diff', 'route'}


def _copy_execution_for_job(attempt):
    return {k: copy.deepcopy(v) for k, v in attempt.items() if k != 'reports'}


def _slim_timeline_for_script(snapshot):
    slim_execs = [
        {k: v for k, v in ex.items() if k not in ('reports', 'prompt_text')}
        for ex in snapshot.get('executions', [])
    ]
    return dict(snapshot, history=[], executions=slim_execs)


def _has_matching_transition_hook(run, task, event, from_state, to_state):
    for hook in run['settings'].get('hooks', []):
        if not hook.get('enabled', True) or hook.get('phase') != 'transition':
            continue
        target_sel = hook.get('target') or {}
        if target_sel.get('node') and target_sel['node'] != task['spec']['node']:
            continue
        if target_sel.get('tasks') and target_sel['tasks'] != task['id']:
            continue
        if hook.get('event') and hook['event'] != event:
            continue
        if hook.get('from') and hook['from'] != from_state:
            continue
        if hook.get('to') and hook['to'] != to_state:
            continue
        if hook.get('frequency') == 'once' and any(
            f.get('hook') == hook.get('id') for f in run.get('hook_firings', [])
        ):
            continue
        return True
    return False


def validate_pre_burn_gate(pbg, nodes):
    if pbg is None or isinstance(pbg, bool):
        return
    if not isinstance(pbg, dict):
        raise Invalid('pre_burn_gate must be a boolean, object or null')
    unknown = set(pbg) - _PRE_BURN_GATE_KEYS
    if unknown:
        raise Invalid('Unknown pre_burn_gate field(s): ' + ', '.join(sorted(unknown)))
    if 'enabled' in pbg and type(pbg['enabled']) is not bool:
        raise Invalid('pre_burn_gate.enabled must be a boolean')
    if 'seconds' in pbg:
        secs = pbg['seconds']
        if type(secs) not in (int, float) or not math.isfinite(secs) or secs <= 0:
            raise Invalid('pre_burn_gate.seconds must be a positive finite number')
    if 'nodes' in pbg and pbg['nodes'] is not None:
        if not isinstance(pbg['nodes'], list) or any(not isinstance(n, str) or n not in nodes for n in pbg['nodes']):
            raise Invalid('pre_burn_gate.nodes must reference declared node IDs')
    if 'tasks' in pbg and pbg['tasks'] is not None:
        if not isinstance(pbg['tasks'], list) or any(not isinstance(t, str) or not t.strip() for t in pbg['tasks']):
            raise Invalid('pre_burn_gate.tasks must be a list of non-empty task IDs')
    for field in ('gate_label', 'why_pivoted', 'rationale', 'route'):
        if field in pbg and pbg[field] is not None and not isinstance(pbg[field], str):
            raise Invalid(f'pre_burn_gate.{field} must be text')
    if 'recipe_diff' in pbg and pbg['recipe_diff'] is not None:
        if not isinstance(pbg['recipe_diff'], list) or any(not isinstance(x, str) for x in pbg['recipe_diff']):
            raise Invalid('pre_burn_gate.recipe_diff must be a list of strings')


def initialize_run(run, bindings=None):
    run.update(schema_version=2, operator_protocol=1, agent_sessions=[], task_dispositions={}, user_requests=[], settings=settings_defaults(run['title']), records={}, tasks={},
               notifications=[], hook_firings=[], diagnostics=[], agent_failures=0)
    run['settings']['fallback_node'] = run['loop_definition'].get('fallback_node')
    run['settings']['global_agent_node'] = run['loop_definition'].get('global_agent_node')
    validate_bindings(run['loop_definition'], run['implementations'], {} if bindings is None else bindings)
    run['settings']['bindings'] = copy.deepcopy({} if bindings is None else bindings)
    # Run creation is a Timeline write, not a scheduler responsibility.
    if run['loop_definition'].get('seed'):
        add_task(run, run['loop_definition']['seed'], {'entry': True})


def latest(run, record_id):
    versions = run['records'].get(record_id, [])
    return versions[-1] if versions else None


def record_version(run, record_id, revision=None):
    versions = run['records'].get(record_id, [])
    if not versions:
        return None
    if revision is None:
        return versions[-1]
    return next((v for v in versions if v['revision'] == revision), None)


def end_condition(run):
    """Two explicit Timeline paths to the terminal state; no inferred completion task."""
    signal = run['settings'].get('termination_signal', '').strip()
    if signal:
        return signal, None
    rule = run['settings'].get('completion_rule')
    if rule is None:
        return None, None
    context = {'settings': run['settings'], 'inputs': run['inputs'],
               'records': {key: versions[-1]['value'] for key, versions in run['records'].items() if versions},
               'completed': completed_counts(run,run['tasks'].values(),lambda task:task['spec']['node']),
               'active_tasks': sum(w['status'] not in END for w in run['tasks'].values())}
    try:
        result = evaluate(rule, context)
        if type(result) is not bool:
            raise Invalid('Completion rule must evaluate to a boolean')
        return ('Timeline completion rule matched' if result else None), None
    except (KeyError, IndexError):
        return None, None  # A referenced result has not arrived yet.
    except (TypeError, ValueError) as exc:
        return None, str(exc)


def agent_exited(run, runtime, error=None, scope_task=None):
    """Count only confirmed exits in the same unresolved abnormal episode."""
    if run['status'] != 'running':
        return
    counter = run if scope_task is None else run['tasks'][scope_task]
    work = task_list(run, runtime, {'scope_task': scope_task})
    abnormal = work['state'] == 'unexpected' or (scope_task is None and bool(run.get('attention_error'))) or (error is not None and any(w['status'] == 'retrying' and contains(run, scope_task, w['id']) for w in run['tasks'].values()))
    if not abnormal:
        counter['agent_failures'] = 0
        return
    if scope_task is None:
        # Global recovery continues the longest unresolved branch failure chain.
        counter['agent_failures'] = max([counter.get('agent_failures', 0)] + [
            run['tasks'].get(item.get('task_id'), {}).get('agent_failures', 0)
            for item in work['items'] if item['kind'] == 'unexpected'])
    error = error or 'Agent exited while the Loop remained abnormal'
    counter['agent_failures'] = counter.get('agent_failures', 0) + 1
    if counter['agent_failures'] >= 3:
        run['status'] = 'paused'
        message = 'Agent 连续失败三次，Loop 已暂停。请检查失败原因后恢复。'
        enqueue(runtime.store,run,uid('agent-failure'),{'message':message},scope_task)['reason']=str(error)
        Store.log(run, 'agent_failure_pause', message, detail={'failures': counter['agent_failures'], 'error': str(error)})
    else:
        Store.log(run, 'agent_retry', 'Agent exited; unresolved abnormal state will wake an Agent again',
                  detail={'failures': counter['agent_failures'], 'error': str(error)})


def declared_readings(node, source, values):
    """Select the declared scalar fields from one execution snapshot."""
    fields = node.get('readout')
    for field in fields if isinstance(fields,list) else []:
        if not isinstance(field,dict) or not isinstance(field.get('path'),str) or not field.get('label'):
            continue
        parts = field['path'].split('.')
        if len(parts)<2 or parts[0]!=source:
            continue
        try:
            fact = path(values,parts[1:])
        except (TypeError,ValueError,KeyError,IndexError):
            continue
        if isinstance(fact,(str,int,float,bool)) and str(fact).strip():
            yield {'label': field['label'], 'value': fact, 'unit': field.get('unit'), 'source': source}


def result_summary(node, port, value):
    """Keep the author's selected result facts readable after the source Run is gone."""
    return ' · '.join(' '.join(str(v) for v in (r['label'],r['value'],r['unit']) if v is not None and v!='')
                      for r in declared_readings(node, 'outputs', {port:value}))


class TimelineRuntime:
    def __init__(self, engine):
        self.engine, self.store = engine, engine.store

    def wake(self, run_id=None):
        engine = getattr(self, 'engine', None)
        wake_fn = getattr(engine, 'wake', None)
        if callable(wake_fn):
            wake_fn(run_id)
        else:
            from loop_anything.runtime.engine import wake_engines
            wake_engines(self.store, run_id)

    def _enter_passive_waiting(self, run, e, task, now=None, reason='External execution waiting for callback'):
        now = time.time() if now is None else now
        lifecycle = lifecycle_definition(e['implementation'])
        prev_state = e.get('lifecycle_state', lifecycle['initial'])
        states = ({lifecycle['initial']} | {r['from'] for r in lifecycle['transitions']}
                  | {r['to'] for r in lifecycle['transitions']})
        if prev_state == 'submitting' and 'waiting' in states:
            e['lifecycle_state'] = 'waiting'
            Store.log(run, 'transition', reason, e['id'],
                      {'from': prev_state, 'event': 'waiting', 'to': 'waiting', 'source': 'engine', 'accepted': True})
        e['status'] = 'waiting'
        task['status'] = 'waiting'
        wait_timeout = e['implementation'].get('wait_timeout')
        if wait_timeout is not None:
            e.setdefault('wait_deadline', now + wait_timeout)
            e['wake_at'] = e['wait_deadline']
        else:
            e.pop('wake_at', None)
        e.pop('poll_after', None)

    def resolve_inputs(self, run, tasks):
        values, sources, missing = {}, {}, []
        for task_id in tasks['spec'].get('after', []):
            before = run['tasks'].get(task_id)
            if not before or before['status'] not in ('completed', 'skipped'):
                missing.append({'action': task_id, 'reason': 'order_dependency', 'status': before['status'] if before else 'missing'})
        node = timelines.node_for_task(run, tasks)
        for name, source in tasks['spec']['inputs'].items():
            try:
                if 'record' in source or 'records' in source:
                    from loop_anything.runtime.model import record_refs
                    refs = record_refs(source)
                    records = [record_version(run, rid, revision) for rid, revision in refs]
                    absent = [ref for ref, rec in zip(refs, records) if rec is None]
                    if absent:
                        missing.extend({'input': name, 'record': rid, 'revision': revision or 1, 'reason': 'missing_record'} for rid, revision in absent)
                        continue
                    value = [path(rec['value'], source.get('path', '')) for rec in records]
                    provenance = [{'record': rec['id'], 'revision': rec['revision'], 'execution': rec['producer']} for rec in records]
                    if 'record' in source:
                        value, provenance = value[0], provenance[0]
                elif 'run' in source:
                    value, provenance = path(run['inputs'], source['run']), {'run_input': source['run']}
                elif 'settings' in source:
                    value = path(run['settings'], source['settings'])
                    provenance = {'settings': source['settings'], 'revision': run['settings']['revision']}
                else:
                    value, provenance = copy.deepcopy(source['literal']), {'literal': True}
                contract(value, node['inputs'][name], name)
                values[name], sources[name] = copy.deepcopy(value), provenance
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                missing.append({'input': name, 'reason': 'invalid_input', 'detail': str(exc)})
        ident, implementation = selected(run, tasks)
        if not missing and implementation is None:
            missing.append({'reason': 'missing_implementation', 'node': tasks['spec']['node']})
        try:
            check_parameters(implementation, tasks['spec'].get('parameters', {}), 'Implementation ' + str(ident) + ' parameters')
        except Invalid as exc:
            missing.append({'reason': 'invalid_parameters', 'implementation': ident, 'detail': str(exc)})
        return values, sources, missing

    def _soft_gate_spec(self, run, tasks):
        gate = run['settings'].get('pre_burn_gate')
        if not gate:
            return None
        if gate is True:
            cfg = {'enabled': True, 'seconds': 900}
        elif isinstance(gate, dict):
            if not gate.get('enabled', True):
                return None
            cfg = gate
        else:
            return None
        target_nodes = cfg.get('nodes')
        target_tasks = cfg.get('tasks')
        if isinstance(target_tasks, list) and target_tasks:
            if tasks['id'] not in target_tasks:
                return None
        elif isinstance(target_nodes, list) and target_nodes:
            if tasks['spec']['node'] not in target_nodes:
                return None
        else:
            if tasks['spec']['node'] == '$flow_agent' or tasks['origin'].get('flow_agent') or tasks['origin'].get('fallback'):
                return None
            if tasks['origin'].get('entry'):
                impl = selected(run, tasks)[1] or {}
                if impl.get('kind') == 'agent' and not any(impl.get(k) for k in ('command', 'executor')):
                    return None
        return cfg

    def _apply_soft_gate(self, run, tasks, hook_id, gate_cfg):
        now = time.time()
        rev = tasks.get('revision', 1)
        key = f'{hook_id}:{tasks["id"]}:r{rev}'
        firing = next((f for f in run['hook_firings'] if f['id'] == key), None)
        if firing is not None:
            if firing['status'] == 'held':
                if run.get('status') != 'paused' and not firing.get('paused_at') and now >= firing.get('expires_at', now + 900):
                    firing.update(status='auto_released', released_at=now)
                    Store.log(run, 'gate_auto_released', '15m soft gate expired without pause; auto-dispatching ' + tasks['id'],
                              detail={'gate': firing['id'], 'task_id': tasks['id']})
                    return False
                return True
            return False

        seconds = float(gate_cfg.get('seconds', 900))
        mins = max(1, int(round(seconds / 60.0)))
        short_run = run['id'].removeprefix('run-')[:6]
        task_tag = str(tasks['spec'].get('round') or tasks['spec'].get('ref') or tasks['id'])
        ref = f'r-{short_run}/gate-{task_tag}'
        node_doc = timelines.node_for_task(run, tasks)
        task_title = str(tasks['spec'].get('round') or tasks['spec'].get('ref') or node_doc.get('label') or tasks['id'])
        rationale = str(
            gate_cfg.get('why_pivoted')
            or gate_cfg.get('rationale')
            or (tasks['spec'].get('parameters') or {}).get('rationale')
            or run['settings'].get('objective')
            or f'准备启动节点 {task_title}'
        ).strip()
        raw_diff = gate_cfg.get('recipe_diff')
        if isinstance(raw_diff, list) and raw_diff:
            recipe_diff = [str(x) for x in raw_diff[:4] if str(x).strip()]
        else:
            params = tasks['spec'].get('parameters') or {}
            sensitive_re = re.compile(r'(?i)(?:token|api[_-]?key|secret|password|passwd|auth)')
            recipe_diff = [
                f'{k}={v}' for k, v in params.items()
                if k != 'rationale' and not sensitive_re.search(str(k)) and isinstance(v, (str, int, float, bool))
            ][:4]
            if not recipe_diff:
                resolved_vals = self.resolve_inputs(run, tasks)[0]
                recipe_diff = [
                    f"{r['label']}={r['value']}"
                    for r in declared_readings(node_doc, 'inputs', resolved_vals)
                    if r.get('label') and not sensitive_re.search(str(r.get('label', '')))
                    and isinstance(r.get('value'), (str, int, float, bool))
                ][:4]

        firing = {
            'id': key,
            'hook': hook_id,
            'tasks': tasks['id'],
            'action': 'soft_gate',
            'status': 'held',
            'at': now,
            'expires_at': now + seconds,
            'seconds': seconds,
            'ref': ref,
            'title': task_title,
            'why_pivoted': rationale,
            'recipe_diff': recipe_diff,
        }
        run['hook_firings'].append(firing)
        Store.log(run, 'soft_gate', f'Soft gate held {int(seconds)}s before {tasks["id"]}', detail=firing)

        from loop_anything.runtime import work as work_runtime
        from loop_anything.runtime.notifications import outlet_info
        link = work_runtime.topic_deep_link(self.store, run.get('timeline_id', ''), focus='next-move', engine=self.engine, shareable_only=True)
        label_bit = (' · ' + str(gate_cfg['gate_label']).strip()) if gate_cfg.get('gate_label') else ''
        line1 = f'⏳ [{mins}m 后自动放行{label_bit}] {run["title"]} · 拟启动节点 {task_title}'
        line2 = f'执行依据：{rationale[:140]}'
        line3 = f"参数配置：{', '.join(recipe_diff) if recipe_diff else '沿用当前配置'}"
        line4 = (
            f'如需暂停或微调参数，请打开工作台或让 Agent 调用 control_run：{link} [ref:{ref}]'
            if link else
            f'如需暂停或微调参数，请打开工作台或让 Agent 调用 control_run(action="pause"|"adjust_gate", ref="{ref}")'
        )
        msg = '\n'.join([line1, line2, line3, line4])

        tl_sub = (run.get('timeline') or {}).get('subscription')
        if isinstance(tl_sub, dict) and tl_sub.get('route'):
            info = outlet_info(self.store, tl_sub['route'])
            target_route = 'workspace' if (info['is_group'] or tl_sub.get('preset') == 'stop_loss') else tl_sub['route']
        else:
            req_route = gate_cfg.get('route', 'default')
            eff_route = run['settings'].get('notification_route', 'user') if req_route == 'default' else req_route
            info = outlet_info(self.store, eff_route) if eff_route not in ('user', 'workspace', 'default') else {'is_group': False}
            target_route = 'workspace' if info.get('is_group') else req_route
        enqueue(
            self.store,
            run,
            key,
            {'message': msg, 'route': target_route, 'format': 'lockscreen', 'lockscreen_text': True},
            tasks['id'],
            tasks.get('execution_id'),
        )
        return True

    def _update_gated_task_parameters(self, run, task, patch):
        if not isinstance(patch, dict) or not patch:
            return
        merged = dict(task['spec'].get('parameters') or {}, **copy.deepcopy(patch))
        candidate = dict(task['spec'], parameters=merged)
        check_task(run['loop_definition'], candidate, node=timelines.node_for_task(run, task))
        check_selection(run, candidate, contract_id=task.get('contract_id'))
        task['spec']['parameters'] = merged
        task['revision'] = task.get('revision', 1) + 1

    def _consume_gate_events(self, run):
        held_firings = [f for f in run['hook_firings'] if f.get('status') == 'held' and f.get('action') in ('soft_gate', 'pause')]
        for ev in run['events']:
            if ev.get('consumed_by') or ev.get('name') not in ('pause', 'release_gate', 'adjust_gate', 'gate_control'):
                continue
            payload = ev.get('payload') if isinstance(ev.get('payload'), dict) else {}
            act = payload.get('action', ev['name']) if ev['name'] == 'gate_control' else ev['name']
            if act not in ('pause', 'release_gate', 'adjust_gate'):
                continue
            ev_key = ev.get('key')
            matched = next(
                (
                    f for f in held_firings
                    if f['status'] == 'held'
                    and (
                        (not ev_key and not ev.get('task_id'))
                        or ev_key in (f['id'], f.get('ref'), f.get('tasks'))
                        or ev.get('task_id') == f.get('tasks')
                    )
                ),
                None,
            )
            if matched is None:
                if act == 'pause' and not ev.get('task_id'):
                    run['status'] = 'paused'
                    ev['consumed_by'] = 'run:pause'
                    Store.log(run, 'pause', 'Run paused by external event', detail={'event_id': ev['id']})
                continue
            task = run['tasks'].get(matched['tasks'])
            if task and isinstance(payload.get('parameters'), dict) and payload['parameters']:
                try:
                    old_rev = task.get('revision', 1)
                    self._update_gated_task_parameters(run, task, payload['parameters'])
                    # Rebind firing ID if task revision bumped so released gate matches the updated task
                    if task.get('revision', 1) != old_rev and matched['action'] == 'soft_gate':
                        matched['id'] = f"{matched['hook']}:{task['id']}:r{task['revision']}"
                    matched['recipe_diff'] = [f'{k}={v}' for k, v in (task['spec'].get('parameters') or {}).items()
                                              if k != 'rationale' and isinstance(v, (str, int, float, bool))][:4]
                except Invalid as exc:
                    ev['consumed_by'] = 'rejected'
                    Store.log(run, 'event_rejected', str(exc))
                    continue
            ev['consumed_by'] = matched['id']
            if act == 'pause':
                run['status'] = 'paused'
                matched['paused_at'] = time.time()
                Store.log(run, 'gate_paused', 'Soft gate intercepted; Run paused', detail={'gate': matched['id'], 'event_id': ev['id']})
            elif act == 'release_gate' or (act == 'adjust_gate' and payload.get('release', True)):
                matched.update(status='released', released_at=time.time())
                matched.pop('paused_at', None)
                if matched.get('action') == 'soft_gate' and run.get('status') == 'paused':
                    run['status'] = 'running'
                    run['agent_failures'] = 0
                Store.log(run, 'gate_released', 'Gate released by external event', detail={'gate': matched['id'], 'event_id': ev['id']})
            else:
                Store.log(run, 'gate_adjusted', 'Gated task parameters adjusted', detail={'gate': matched['id'], 'event_id': ev['id']})

    def apply_hooks(self, run, tasks, phase, transition=None):
        held = False
        if phase == 'before':
            soft_cfg = self._soft_gate_spec(run, tasks)
            if soft_cfg is not None:
                held |= self._apply_soft_gate(run, tasks, 'pre_burn_gate', soft_cfg)
        for hook in run['settings']['hooks']:
            if not hook.get('enabled', True) or hook['phase'] != phase:
                continue
            target = hook['target']
            if target.get('node') and target['node'] != tasks['spec']['node']:
                continue
            if target.get('tasks') and target['tasks'] != tasks['id']:
                continue
            if phase == 'transition' and any(hook.get(k) and hook[k] != transition.get(k) for k in ('event','from','to')):
                continue
            if hook['action'] == 'soft_gate':
                if hook['frequency'] == 'once' and any(f['hook'] == hook['id'] and f.get('tasks') != tasks['id'] for f in run['hook_firings']):
                    continue
                held |= self._apply_soft_gate(run, tasks, hook['id'], hook)
                continue
            key = hook['id'] + ':' + tasks['id'] + (':' + tasks['execution_id'] + ':' + transition['report_id'] if transition else '')
            firing = next((f for f in run['hook_firings'] if f['id'] == key), None)
            if firing:
                held |= firing['action'] == 'pause' and firing['status'] == 'held'
                continue
            if hook['frequency'] == 'once' and any(f['hook'] == hook['id'] for f in run['hook_firings']):
                continue
            firing = {'id': key, 'hook': hook['id'], 'tasks': tasks['id'], 'action': hook['action'],
                      'status': 'held' if hook['action'] == 'pause' else 'queued', 'at': time.time()}
            run['hook_firings'].append(firing)
            if hook['action'] == 'pause':
                held = True
                Store.log(run, 'gate', 'Paused before ' + tasks['id'], detail=firing)
            elif hook['action']=='signal':
                firing.update(status='published',signal=hook['name'],phase=phase)
            else:
                context={'inputs': (self.resolve_inputs(run,tasks)[0] if phase=='before' else self.engine.execution(run,tasks['execution_id']).get('inputs',{}) if tasks.get('execution_id') else {}), 'parameters':tasks['spec'].get('parameters',{}), 'settings':run['settings'], 'transition':transition or {}, 'outputs':(self.engine.execution(run,tasks['execution_id']).get('outputs',{}) if tasks.get('execution_id') else {})}
                from loop_anything.runtime.timeline_model import expand
                try:
                    message=expand(hook.get('message') or (tasks['id']+': '+phase),context)
                    validate_notice({'message':message,'route':hook.get('route','default')})
                    error=None
                except (KeyError,TypeError,ValueError) as exc:message=hook.get('message') or 'Notification';error='Invalid notification template: '+str(exc)
                notice=enqueue(self.store,run,key,{'message':message,'route':hook.get('route','default')},tasks['id'],tasks.get('execution_id'))
                if error:notice.update(status='fault',error=error)

        return held

    def diagnose(self, run):
        diagnostics = [{'kind': 'budget_exhausted', 'tasks': w['id'], 'detail': w['budget_error']}
                       for w in run['tasks'].values() if w.get('budget_error')]
        diagnostics.extend({'kind': 'observation_error', 'tasks': e['task_id'], 'detail': e['observation_error']}
                           for e in run['executions'] if e.get('observation_error') and run['tasks'][e['task_id']].get('execution_id') == e['id'] and e['status'] not in END)
        producers = {}
        for tasks in run['tasks'].values():
            if tasks['status'] in ('stale', 'cancelled'):
                continue
            for output in tasks['spec']['outputs'].values():
                producers[(output['id'], output.get('expected_revision', 0) + 1)] = tasks['id']
        deps = {}
        for tasks in run['tasks'].values():
            if tasks['status'] != 'blocked':
                continue
            deps[tasks['id']] = []
            for item in tasks['wait_reasons']:
                if item.get('reason') == 'missing_implementation':
                    diagnostics.append({'kind': 'missing_implementation', 'tasks': tasks['id'], **item})
                    continue
                if item.get('action'):
                    deps[tasks['id']].append(item['action'])
                    before = run['tasks'].get(item['action'])
                    if not before or before['status'] in ('fault', 'cancelled', 'stale'):
                        diagnostics.append({'kind': 'order_dependency_gap', 'tasks': tasks['id'], **item})
                    continue
                producer = producers.get((item.get('record'), item.get('revision', 1)))
                if producer:
                    deps[tasks['id']].append(producer)
                    status = run['tasks'][producer]['status']
                    if status == 'fault':
                        diagnostics.append({'kind': 'upstream_fault', 'tasks': tasks['id'], 'producer': producer})
                    elif status == 'completed':
                        diagnostics.append({'kind': 'dependency_gap', 'tasks': tasks['id'], 'producer': producer, **item})
                    elif status == 'skipped':
                        diagnostics.append({'kind': 'skipped_dependency', 'tasks': tasks['id'], 'producer': producer, 'record': item.get('record')})
                elif item.get('record'):
                    diagnostics.append({'kind': 'dependency_gap', 'tasks': tasks['id'], **item})
                else:
                    diagnostics.append({'kind': 'invalid_input', 'tasks': tasks['id'], **item})
        def cyclic(start, node, visited):
            return any(n == start or (n not in visited and cyclic(start, n, visited | {n})) for n in deps.get(node, []))
        for task_id in deps:
            if cyclic(task_id, task_id, {task_id}):
                diagnostics.append({'kind': 'dependency_cycle', 'tasks': task_id})
        active = any(w['status'] not in END for w in run['tasks'].values())
        _, rule_error = end_condition(run)
        if rule_error:
            diagnostics.append({'kind': 'invalid_completion_rule', 'detail': rule_error})
        if diagnostics != run['diagnostics']:
            run['diagnostics'] = diagnostics
            if diagnostics:
                Store.log(run, 'diagnostics', 'Run readiness needs inspection', detail=diagnostics)

    def advance_loops(self, run_id):
        from loop_anything.runtime.loop_calls import advance
        advance(self,run_id)

    def tick(self, run_id):
        self.advance_loops(run_id)
        jobs, deliveries = [], []
        with self.store.edit(run_id) as run:
            from loop_anything.runtime.timelines import advance_continuations
            advance_continuations(self.store, run, self)
            if run['status'] == 'running' or (run['status'] == 'paused' and run['settings'].get('termination_signal')):
                reason, _ = end_condition(run) if not run.get('superseded_by') else (None, None)
                if reason:
                    self.end_run(run, reason)
            if run['status'] == 'running':
                if not run.get('superseded_by'):
                    self._consume_gate_events(run)
                if run['status'] == 'running' and not run.get('superseded_by'):
                    self.apply_retries(run)
                # Observe/consume existing tasks before admitting new tasks.
                for e in run['executions']:
                    if run['status'] != 'running':break
                    tasks = run['tasks'][e['task_id']]
                    if e['status'] != 'waiting' or e.get('worker_active') or e.get('observation_error') or monitor_ended(run, e):
                        continue
                    implementation = e['implementation']
                    if implementation['kind']=='loop':
                        continue  # The called Run is observed in the transaction above, without a worker.
                    if implementation['kind'] == 'event':
                        event = next((v for v in run['events'] if not v.get('consumed_by') and
                            (not v.get('task_id') or v['task_id']==tasks['id']) and v['name'] == implementation['event'] and v.get('key') == e.get('wait',{}).get('key',tasks['spec'].get('parameters', {}).get('event_key')) and (e.get('wait',{}).get('deadline') is None or v['at'] <= e['wait']['deadline'])), None)
                        if event:
                            try:
                                self.report_in_run(run, e, {'event': 'completed', 'report_id': 'event:' + event['id'], 'envelope': {'outputs': event['payload']}}, 'event')
                                event['consumed_by'] = e['id']
                            except Invalid as exc:
                                event['consumed_by'] = 'rejected'
                                Store.log(run, 'event_rejected', str(exc))
                        elif e.get('wait',{}).get('deadline',float('inf')) <= time.time():
                            self.report_in_run(run,e,{'event':'timeout','report_id':'timeout:'+e['id'],'detail':{'message':'Waiting deadline reached'}},'engine')
                    elif implementation['kind'] == 'timer':
                        if e['wait']['until'] <= time.time():
                            try:self.report_in_run(run,e,{'event':'completed','report_id':'timer:'+e['id'],'envelope':{'outputs':e['wait']['outputs']}},'engine')
                            except Invalid as exc:self.report_in_run(run,e,{'event':'process_error','report_id':'timer-error:'+e['id'],'detail':{'message':str(exc)}},'engine')
                    elif implementation['kind'] == 'external':
                        now = time.time()
                        deadline = e.get('wait_deadline')
                        if deadline is not None and deadline <= now:
                            self.report_in_run(
                                run,
                                e,
                                {'event': 'timeout', 'report_id': 'timeout:' + e['id'],
                                 'detail': {'message': 'External waiting deadline reached'}},
                                'engine',
                            )
                        elif implementation.get('observe') and e.get('wake_at') is not None and e['wake_at'] <= now:
                            e['status'] = tasks['status'] = 'executing'
                            jobs.append((_copy_execution_for_job(e), True))
                    elif e.get('wake_at') is not None and e['wake_at'] <= time.time():
                        e['status'] = tasks['status'] = 'executing'
                        jobs.append((_copy_execution_for_job(e), True))
                candidates = sorted(run['tasks'].values(), key=lambda task: scope_for(run, task) is not None)
                for tasks in candidates:
                    if run.get('superseded_by'):break
                    if tasks['status'] not in PENDING:
                        continue
                    values, sources, missing = self.resolve_inputs(run, tasks)
                    tasks['wait_reasons'] = missing
                    if missing:
                        tasks['status'] = 'blocked'
                        continue
                    tasks['status'] = 'ready'
                    if self.apply_hooks(run, tasks, 'before'):
                        tasks['status'] = 'held'
                        continue
                    implementation = selected(run, tasks)[1]
                    if implementation['kind'] == 'agent':
                        if 'task:' + tasks['id'] in run.get('task_dispositions', {}):
                            continue
                        if not scope_available(run, tasks['id']):
                            continue
                    try:
                        self.check_budget(run, tasks)
                        if implementation['kind'] == 'agent' and agent_calls(run) >= run['loop_definition'].get('limits', {}).get('max_agent_calls', float('inf')):
                            raise Invalid('Declared Agent-call budget prevents dispatch')
                    except Invalid as exc:
                        tasks.update(status='fault', budget_error=str(exc))
                        Store.log(run, 'budget_exhausted', tasks['id'])
                        continue
                    e = self.new_execution(run, tasks, implementation, values, sources)
                    # A called Run has no inline starter. Leave its manual entry
                    # claimable, just like a decision with no automatic executor.
                    manual_entry = run.get('parent_call') and tasks['origin'].get('entry')
                    if implementation['kind'] == 'agent' and (implementation.get('command') or
                            not (manual_entry or tasks['origin'].get('flow_agent'))):
                        acquire_in_run(run, 'background', e['token'], e['id'])
                    if implementation['kind']=='loop':
                        e['status']='waiting'
                    elif implementation['kind'] in ('event','timer'):
                        try:
                            e['wait']=wait_values(implementation,{'inputs':values,'parameters':e['parameters'],'settings':run['settings']})
                            e['status']='waiting'
                        except (Invalid,KeyError,TypeError) as exc:
                            self.report_in_run(run,e,{'event':'process_error','report_id':'wait-config:'+e['id'],'detail':{'message':str(exc)}},'engine')
                    elif implementation['kind'] == 'approval':
                        e['status'] = 'approval'
                    elif implementation['kind'] == 'external' and not implementation.get('command'):
                        self._enter_passive_waiting(run, e, tasks)
                    elif implementation['kind'] == 'agent' and not implementation.get('command'):
                        e['status'] = 'decision'
                    else:
                        jobs.append((_copy_execution_for_job(e), False))
                    if e['status'] in ('decision', 'approval', 'waiting'):
                        e['started_at'] = time.time()
                    tasks['status'] = e['status']
                    Store.log(run, 'dispatched', tasks['id'] + ' → ' + e['node'], e['id'], {'sources': sources, 'origin': tasks['origin']})
                if not run.get('superseded_by'):self.diagnose(run)
                tasks = task_list(run, self)
                run['attention_state'] = 'unexpected' if run.get('attention_error') else tasks['state']
                if tasks['state'] != 'unexpected' and not run.get('attention_error') and not run.get('agent_sessions'):
                    run['agent_failures'] = 0
                    for task in run['tasks'].values():
                        task.pop('agent_failures', None)
                if run.get('attention_error') or any(t['kind'] in ('unexpected', 'request') for t in tasks['items']):
                    fallback = run['settings'].get('fallback_node')
                    pending = any(w['origin'].get('fallback') and w['status'] in PENDING | IN_FLIGHT | {'retrying'} for w in run['tasks'].values())
                    if fallback and not pending:
                        node = node_for(run, fallback)
                        previous = next((w for w in reversed(list(run['tasks'].values()))
                                         if w['origin'].get('fallback') and w['spec']['node'] == fallback and w['status'] == 'fault'), None)
                        try:
                            self.check_budget(run, {'spec': {'node': fallback}})
                            if agent_calls(run) >= run['loop_definition'].get('limits', {}).get('max_agent_calls', float('inf')):
                                raise Invalid('Declared Agent-call budget prevents fallback')
                            if previous and run.get('agent_failures', 0):
                                from loop_anything.interfaces.agent_tasks import change_task_in_run
                                change_task_in_run(run, {'task_id': previous['id'], 'operation': 'retry',
                                                        'reason': 'Retry configured fallback after confirmed Agent failure'}, {'kind': 'engine'})
                            else:
                                ident = uid('fallback')
                                spec = {'id': ident, 'node': fallback, 'inputs': {},
                                        'outputs': {p: {'id': ident + '.' + p} for p in node['outputs']}}
                                add_task(run, spec, {'fallback': True, 'issues': copy.deepcopy(tasks['items'])})
                        except Invalid as exc:
                            run['attention_error'] = str(exc)
                reason, _ = end_condition(run)
                if reason:
                    self.end_run(run, reason)
            # Notifications may finish delivery while business tasks is paused/complete.
            now_ts = time.time()
            for notification in run['notifications']:
                if notification['status'] != 'pending':
                    continue
                if notification.get('next_retry_at') and notification['next_retry_at'] > now_ts:
                    continue
                if notification['route'] != 'workspace' and 'sender' not in notification:
                    try:
                        route=run['settings'].get('notification_route',notification['route']) if notification['route']=='user' and 'requested_route' not in notification else notification['route']
                        from loop_anything.runtime.notifications import delivery_context
                        notification['route'],notification['sender']=sender_for(self.store,delivery_context(run,notification.get('context')),route)
                        if isinstance(notification.get('sender'), dict) and notification['sender'].get('_conversation'):
                            notification['conversation'] = notification['sender'].pop('_conversation')
                            notification['conversation_id'] = notification['sender'].pop('_conversation_id', None)
                    except NotificationConfigurationError as exc:
                        notification.update(status='waiting_configuration',error=str(exc));continue
                notification.pop('next_retry_at', None)
                notification.update(status='sending', token=uid('delivery'), attempt=notification['attempt'] + 1)
                deliveries.append(copy.deepcopy(notification))
        if jobs or deliveries:
            snapshot = run
            for e, observe in jobs:
                self.engine.spawn(self.execute, run_id, e, snapshot, observe)
            for notification in deliveries:
                self.engine.spawn(self.deliver, run_id, notification, snapshot)
        self.engine.prune_futures()

    def end_run(self, run, reason):
        run['status'] = 'completed'
        run['completion'] = {'reason': reason, 'at': time.time(), 'settings_revision': run['settings']['revision']}
        for e in run['executions']:
            if e.get('retry', {}).get('status') == 'pending':
                e['retry']['status'] = 'superseded'
        for tasks in run['tasks'].values():
            if tasks['status'] not in END:
                tasks['status'] = 'cancelled'
                if tasks.get('execution_id'):
                    self.engine.execution(run, tasks['execution_id']).update(status='cancelled')
                    revoke_execution_token(self.engine.execution(run, tasks['execution_id']))
        Store.log(run, 'completed', 'Engine entered terminal state: ' + reason)
        enqueue(self.store,run,'completed:'+run['id'],{'message':'运行已完成'})['reason']=reason

    def check_budget(self, run, tasks):
        limits = run['loop_definition'].get('limits', {})
        attempts = run['executions']
        if (len(attempts) >= limits.get('max_attempts', float('inf')) or
            sum(e['node'] == tasks['spec']['node'] for e in attempts) >= limits.get('attempts_by_node', {}).get(tasks['spec']['node'], float('inf'))):
            raise Invalid('Declared attempt budget prevents dispatch')

    def new_execution(self, run, tasks, implementation, values, sources):
        tasks.setdefault('revision', 1)
        contract_id = tasks.get('contract_id')
        loop_key = timelines.contract_for(run, contract_id)['loop_key'] if contract_id else run.get('loop_key')
        e = dict(id=uid('exec'), task_id=tasks['id'], node=tasks['spec']['node'],
                 **({'loop_key': loop_key} if loop_key is not None else {}),
                 **({'contract_id': contract_id} if contract_id else {}),
                 inputs=values, sources=sources,
                 task_revision=tasks['revision'], task_spec=copy.deepcopy(tasks['spec']),
                 parameters=copy.deepcopy(tasks['spec'].get('parameters', {})), status='executing', token=uid('attempt'),
                 settings_revision=run['settings']['revision'],
                 implementation_id=selected(run, tasks)[0], implementation=copy.deepcopy(implementation), created_at=time.time(), started_at=None, attempt=tasks.get('attempts', 0) + 1)
        if tasks.get('assistance_resume'):
            e['assistance_resume']=copy.deepcopy(tasks['assistance_resume'])
            e['native_session']=copy.deepcopy(e['assistance_resume']['native_session'])
            e['implementation_id']=e['assistance_resume'].get('implementation_id')
        tasks['execution_id'], tasks['attempts'] = e['id'], e['attempt']
        e['implementation']['lifecycle'] = lifecycle_definition(implementation)
        e['lifecycle_state'] = e['implementation']['lifecycle']['initial']
        run['executions'].append(e)
        Store.log(run, 'transition', 'Execution entered initial state', e['id'],
                  {'from': None, 'event': 'start', 'to': e['lifecycle_state'], 'source': 'engine', 'accepted': True})
        return e

    def check_owner(self, run, e, token):
        if run['status'] in ('completed', 'terminated') or e['status'] not in IN_FLIGHT or e['token'] != token:
            raise Conflict('Execution no longer owns this tasks')
        tasks = run['tasks'][e['task_id']]
        if e['implementation']['kind'] == 'agent':
            require_scope(run, require_owner(run, token), e['task_id'])
        if tasks.get('execution_id')!=e['id'] or tasks['revision']!=e['task_revision']:
            raise Conflict('Execution no longer owns this Task revision')
        # Reports retain the inputs and source versions captured at dispatch.

    def commit_in_run(self, run, e, envelope):
        if not isinstance(envelope, dict) or not isinstance(envelope.get('outputs', {}), dict) or not isinstance(envelope.get('tasks', []), list):
            raise Invalid('Completion envelope requires object outputs and array tasks')
        node = timelines.node_for_attempt(run, e)
        schemas = timelines.schemas_for_attempt(run, e)
        tasks = run['tasks'][e['task_id']]
        outputs = envelope.get('outputs', {})
        output_types = {p: v['record_type'] for p, v in node['outputs'].items()}
        if run.get('superseded_by') and any(envelope.get(k) for k in ('tasks','operations','settings')):
            raise Conflict('An original execution may deliver results but cannot arrange new work')
        validate_result(run['loop_definition'], e['node'], outputs, node=node, records=schemas)
        context = {'outputs': outputs, 'inputs': e['inputs'], 'parameters': e['parameters'],
                   'settings': dict(run['settings'], **envelope.get('settings', {})),
                   'completed': completed_counts(run,run['executions'],lambda e:e['node'])}
        check_assertions(node, context)
        if set(envelope) - {'outputs', 'tasks', 'settings', 'state', 'operations'}:
            raise Invalid('Unknown completion envelope field')
        if envelope.get('settings') is not None:
            if not tasks['origin'].get('entry') and (e['implementation']['kind'] != 'agent' or require_owner(run,e['token']).get('scope_task') is not None):
                raise Invalid('Timeline settings require global scope')
            if set(envelope['settings']) - SEMANTIC_FIELDS - ENDING_FIELDS:
                raise Invalid('Report settings cannot change Engine runtime fields')
            for field in SEMANTIC_FIELDS:
                if run.get('timeline',{}).get(field) and field in envelope['settings'] and envelope['settings'][field]!=run['timeline'][field]:
                    raise Invalid('Existing Timeline '+field+' cannot be overwritten by a work report; use manage_timeline(action=update)')
            candidate = dict(run['settings'], **envelope['settings'])
            validate_settings(candidate)
            if node.get('agent_settings_schema'):
                contract(envelope['settings'], node['agent_settings_schema'], 'settings')
        from loop_anything.runtime.routing import reported_tasks
        plans, plan_contracts = reported_tasks(self.store, run, e, envelope)
        for planned in plans:
            cid = plan_contracts.get(planned.get('id'))
            if cid:
                allowed = [timelines.contract_for(run, cid)['node_id']] if e['implementation']['kind'] == 'agent' else node.get('plan_nodes', [])
            else:
                allowed = list(run['loop_definition']['nodes']) if e['implementation']['kind'] == 'agent' else node.get('plan_nodes', [])
            if planned.get('node') not in allowed:
                raise Invalid('This node cannot propose tasks for ' + str(planned.get('node')))
            check_task(run['loop_definition'], planned, node=timelines.contract_for(run, cid)['node'] if cid else None)
        # Validate every destination before applying any shared-state write.
        for name, value in outputs.items():
            destination = tasks['spec']['outputs'][name]
            reused=e.get('continuation_record_refs',{}).get(name)
            previous = record_version(run,reused['record'],reused['revision']) if reused else latest(run, destination['id'])
            expected = destination.get('expected_revision', 0)
            reuse=bool(tasks.get('continuation_source')) and reused and reused['record']==destination['id'] and previous and previous['value']==value
            if tasks.get('continuation_source') and not reuse:raise Conflict('Continuation must use its exact committed results')
            if not reuse and (previous['revision'] if previous else 0) != expected:
                raise Conflict('Output record revision conflict: ' + destination['id'])
            if previous and not reuse and previous['type'] != output_types[name]:
                raise Invalid('Cannot replace a record with a different type')
        if envelope.get('settings') is not None:
            run['settings'].update(copy.deepcopy(envelope['settings']))
            Store.log(run, 'settings_updated', 'Timeline settings saved with work', e['id'], {'settings': run['settings']})
        from loop_anything.runtime.business_state import apply as apply_state
        apply_state(run,e,envelope.get('state',[]))
        actor = require_owner(run, e['token']) if e['implementation']['kind'] == 'agent' else None
        for planned in attach_tasks(run, plans, e['task_id'], actor):
            add_task(run, planned, {'execution': e['id']}, contract_id=plan_contracts.get(planned['id']))
        operations=envelope.get('operations',[])
        if not isinstance(operations,list):raise Invalid('operations must be task edits')
        if operations:
            from loop_anything.interfaces.agent_tasks import apply_task_edit, TASK_EDIT_SCHEMAS
            for operation in operations:
                if not isinstance(operation,dict) or set(operation)!={'tool','arguments'} or operation['tool'] not in TASK_EDIT_SCHEMAS:
                    raise Invalid('Unknown task operation in completed report')
                if actor is None:raise Invalid('Task operations require a current Agent execution')
                contract(operation['arguments'],TASK_EDIT_SCHEMAS[operation['tool']],'Task operation')
                apply_task_edit(run,operation['tool'],operation['arguments'],{'execution':e['id']},actor)
        refs = {}
        for name, value in outputs.items():
            destination = tasks['spec']['outputs'][name]
            if tasks.get('continuation_source'):
                pinned=e['continuation_record_refs'][name]
                rec=record_version(run,pinned['record'],pinned['revision'])
                refs[name]={'record':rec['id'],'revision':rec['revision']}
                continue
            rec = {'id': destination['id'], 'revision': destination.get('expected_revision', 0) + 1,
                   'type': output_types[name], 'value': copy.deepcopy(value),
                   'producer': e['id'], 'tasks': tasks['id'], 'source_run_id':run['id'], 'at': time.time(), 'sources': copy.deepcopy(e['sources'])}
            summary = result_summary(node, name, value)
            if summary:
                context_label = ' · '.join(str(tasks['spec'][k]) for k in ('round','ref') if tasks['spec'].get(k))
                rec['summary'] = ' · '.join(filter(None,(context_label,summary)))
            run['records'].setdefault(rec['id'], []).append(rec)
            run.setdefault('_new_records', []).append(rec)
            refs[name] = {'record': rec['id'], 'revision': rec['revision']}
        e.update(status='completed', completed_at=time.time(), record_refs=refs, outputs=copy.deepcopy(outputs))
        tasks['status'] = 'completed'
        Store.log(run, 'committed', tasks['id'] + ': shared records committed', e['id'], refs)
        self.apply_hooks(run, tasks, 'after')

    def report_in_run(self, run, e, report, source, stale=False, retry_check_error=True):
        """Ownership is checked by the caller; validate before changing shared records."""
        if not isinstance(report, dict) or set(report) - {'event', 'report_id', 'envelope', 'detail', 'external_id', 'poll_after'}:
            raise Invalid('Unsupported report fields')
        if not all(isinstance(report.get(k), str) and report[k].strip() for k in ('event', 'report_id')):
            raise Invalid('Report needs event and stable report_id')
        if 'detail' in report and not isinstance(report['detail'], dict):
            raise Invalid('Report detail must be an object')
        if 'envelope' in report and not isinstance(report['envelope'], dict):
            raise Invalid('Completion envelope must be an object')
        reports = e.setdefault('reports', {})
        previous = reports.get(report['report_id'])
        fingerprint = digest(report)
        if previous:
            if previous['fingerprint'] != fingerprint:
                raise Conflict('report_id already used for different contents')
            if not stale and not (source == 'monitor' and monitor_ended(run, e)):
                if e.get('worker_active'):
                    e['call_reported'] = True
                if report['event'] == 'progress' and source == 'monitor' and previous['receipt'].get('accepted') and not e.get('observation_error'):
                    e.pop('check_error_count', None)
                    e.pop('last_check_error', None)
            return dict(previous['receipt'], duplicate=True)
        if source == 'monitor' and (stale or monitor_ended(run, e)):
            receipt = {'accepted': False, 'stale': True, 'reason': 'stale_monitor_report', 'task_id': e['task_id'],
                       'execution_id': e['id'], 'state': e.get('lifecycle_state'), 'report_id': report['report_id']}
            reports[report['report_id']] = {'fingerprint': fingerprint, 'receipt': receipt}
            Store.log(run, 'stale_monitor_report', 'Late monitor report recorded without changing task state', e['id'],
                      {'report_id': report['report_id'], 'event': report['event'], 'state': e.get('lifecycle_state'), 'detail': copy.deepcopy(report)})
            return receipt
        if run['status'] in ('completed', 'terminated') or e['status'] in END or e['status'] == 'fault':
            raise Conflict('Execution has ended; cannot report another transition')
        kind = e['implementation']['kind']
        external_id = report.get('external_id', e.get('external_id'))
        if 'poll_after' in report:
            requested_delay = report['poll_after']
            if type(requested_delay) not in (int, float) or not math.isfinite(requested_delay) or requested_delay <= 0:
                raise Invalid('poll_after must be positive and finite')
        event = report['event']
        delay = e.get('poll_after', 10) if event == 'check_error' else report.get('poll_after', e.get('poll_after', 10))
        if type(delay) not in (int, float) or not math.isfinite(delay) or delay <= 0:
            raise Invalid('poll_after must be positive and finite')
        if 'external_id' in report and (kind not in ('external','loop') or not isinstance(external_id, str) or not external_id):
            raise Invalid('external_id requires an external implementation and a nonempty ID')
        if e.get('external_id') and external_id != e['external_id']:
            raise Conflict('A monitor cannot replace the external task identity')
        if event == 'check_error' and (kind not in ('external','loop') or not external_id):
            raise Invalid('check_error requires an external task already submitted')
        if event == 'submitted' and (kind not in ('external','loop') or not external_id):
            raise Invalid('submitted needs the external task ID')
        if 'envelope' in report and event != 'completed':
            raise Invalid('Only completed reports may commit outputs or arrange tasks')
        from loop_anything.runtime.transitions import CHECK_ERROR_BACKOFF_SECONDS, decide_transition, transition_effects
        lifecycle = lifecycle_definition(e['implementation'])
        state = e.get('lifecycle_state', lifecycle['initial'])
        check_errors = e.get('check_error_count', 0)
        context = {'inputs': e['inputs'], 'parameters': e['parameters'], 'settings': run['settings'],
                   'attempt': e['attempt'], 'task_revision': e.get('task_revision'),
                   'check_error_count': check_errors + (1 if event == 'check_error' else 0),
                   'detail': report.get('detail', {}), 'outputs': report.get('envelope', {}).get('outputs', {})}
        task = run['tasks'][e['task_id']]
        decision = decide_transition(lifecycle, state, event, context, task['spec'].get('parameters', {}))
        if (decision['rule'] is None and is_passive_external(e['implementation']) and state == 'submitting'
                and event == 'timeout' and not e.get('worker_active')
                and not any(r['from'] == 'submitting' and r['event'] == 'timeout' for r in lifecycle['transitions'])
                and any(r['from'] == 'waiting' and r['event'] == 'timeout' for r in lifecycle['transitions'])):
            state = 'waiting'
            decision = decide_transition(lifecycle, state, event, context, task['spec'].get('parameters', {}))
        rule, matches, issue = decision['rule'], decision['matches'], decision['issue']
        if rule and rule['to'] == 'retry' and issue is None:
            try:
                candidate = dict(task['spec'], parameters=decision['parameters'])
                check_task(run['loop_definition'], candidate, node=timelines.node_for_task(run, task))
                check_selection(run, candidate, contract_id=task.get('contract_id'))
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                issue = 'Invalid retry parameters: ' + str(exc)
        notices = decision['notices']
        if rule and issue is None:
            issue = decision['notice_issue']
            if issue is None:
                try:
                    for notice in notices:validate_notice(notice)
                except (Invalid, KeyError, IndexError, TypeError, ValueError) as exc:
                    issue = 'Invalid notification parameters: ' + str(exc)
        routed_tasks, route_firings, routed_nodes = [], [], None
        if rule and issue is None:
            from loop_anything.runtime.routing import prepare_routes
            route_context = dict(context, transition={'from': state, 'event': event, 'to': rule['to']})
            if event == 'completed':
                route_context['settings'] = dict(run['settings'], **report.get('envelope', {}).get('settings', {}))
            try:
                routed_tasks, route_firings, routed_nodes = prepare_routes(self.store, run, e, report, route_context)
            except Invalid as exc:
                if source != 'engine':
                    raise
                # An invalid route on a platform-generated error must itself remain actionable.
                issue = str(exc)
        # Decide and apply within the same Store.edit transaction: no stale decision
        # queue or second state store. Result validation/commit remains the writer's job.
        now = time.time()
        check_error_backoff = (CHECK_ERROR_BACKOFF_SECONDS
                               if (retry_check_error and kind == 'external' and e['implementation'].get('observe'))
                               else ())
        effects = transition_effects(decision, report, kind, external_id, delay,
                                     now, issue=issue, check_errors=check_errors,
                                     check_error_backoff=check_error_backoff)
        matched, target = effects['accepted'], effects['target']
        for field in effects['remove_execution']:
            e.pop(field, None)
        if effects['complete']:
            self.commit_in_run(run, e, report.get('envelope', {}))
        e.update(effects['execution'])
        task.update(effects['task'])
        passive_external = is_passive_external(e['implementation'])
        if matched:
            if target in TERMINAL:
                e.pop('wait_deadline', None)
                if passive_external:
                    e.pop('wake_at', None)
                    e.pop('poll_after', None)
                    revoke_execution_token(e)
            elif kind == 'external':
                if event == 'timeout':
                    e.pop('wait_deadline', None)
                wait_timeout = e['implementation'].get('wait_timeout')
                if passive_external:
                    e.pop('poll_after', None)
                    if target == 'waiting' or e.get('status') == 'waiting':
                        e['status'] = 'waiting'
                        task['status'] = 'waiting'
                        if wait_timeout is not None and event != 'timeout':
                            e.setdefault('wait_deadline', now + wait_timeout)
                            e['wake_at'] = e['wait_deadline']
                        else:
                            e.pop('wake_at', None)
                    else:
                        e.pop('wake_at', None)
                else:
                    if e.get('status') == 'waiting' and wait_timeout is not None and event != 'timeout':
                        e.setdefault('wait_deadline', now + wait_timeout)
        else:
            e.pop('wait_deadline', None)
            if passive_external:
                e.pop('wake_at', None)
                e.pop('poll_after', None)
                revoke_execution_token(e)
        if matched:
            if routed_nodes is not None:
                run['historical_contracts'] = routed_nodes
            for spec, origin, cid in routed_tasks:
                add_task(run, spec, origin, contract_id=cid)
            for firing in route_firings:
                if firing['status']=='skipped':
                    message='Route skipped: ' + firing['route_id']
                elif firing.get('flow_agent'):
                    message='Flow decision requested'
                else:
                    message='Event expanded plan: ' + firing['plan']
                Store.log(run, 'route_' + firing['status'], message, e['id'],
                          dict(firing, task_id=task['id'], report_id=report['report_id'], event=event))
        detail_payload = report.get('detail', {})
        obs_first_match = False
        if matched and isinstance(detail_payload, dict):
            node_def = timelines.node_for_attempt(run, e)
            details_panels = node_def.get('details') if isinstance(node_def, dict) else None
            if isinstance(details_panels, list):
                for panel in details_panels:
                    obs = panel.get('observation') if isinstance(panel, dict) else None
                    if not isinstance(obs, dict) or not obs.get('key'):
                        continue
                    try:
                        actual = path(detail_payload, obs['key'])
                    except (KeyError, IndexError, TypeError, ValueError):
                        continue
                    if actual == obs.get('value'):
                        span_key = obs['key'] + '=' + str(obs['value'])
                        spans = e.setdefault('observation_spans', {})
                        span = spans.get(span_key)
                        if span is None:
                            spans[span_key] = {'first': now, 'last': now}
                            obs_first_match = True
                        else:
                            span['last'] = now
        routine_progress = (
            matched and event == 'progress' and state == target
            and check_errors == 0 and not notices and not route_firings
            and not _has_matching_transition_hook(run, task, event, state, target)
        )
        prev_progress = e.get('activity_progress') or {}
        first_progress = e.get('last_progress_at') is None
        progress_fields = (
            {k: detail_payload[k] for k in ('external_status', 'classification', 'phase', 'progress', 'metrics')
             if k in detail_payload}
            if isinstance(detail_payload, dict) else {}
        )
        status_changed = any(
            k in progress_fields and progress_fields[k] != prev_progress.get(k)
            for k in ('external_status', 'classification')
        )
        should_log_transition = (not routine_progress) or first_progress or status_changed or obs_first_match
        detail = {'from': state, 'event': event, 'to': target, 'source': source, 'accepted': matched,
                  'report_id': report['report_id'], 'detail': copy.deepcopy(detail_payload),
                  'rule': copy.deepcopy(rule), 'attempt': e['attempt'], 'task_revision': e.get('task_revision')}
        if not matched:
            detail['matching_rules'] = copy.deepcopy(matches)
        if external_id:
            detail['external_id'] = external_id
        if event == 'check_error':
            detail['check_error_count'] = e.get('check_error_count', 0)
            detail['observation_paused'] = bool(e.get('observation_error'))
        if should_log_transition:
            Store.log(run, 'transition', event if matched else e['error'], e['id'], detail)
        if matched and event == 'progress':
            e['last_progress_at'] = now
            e['progress_count'] = e.get('progress_count', 0) + 1
            progress_changed = False
            if progress_fields:
                prev_clean = {k: v for k, v in prev_progress.items() if k != 'outputs'}
                progress_changed = (prev_clean != progress_fields)
                merged = dict(progress_fields)
                if 'outputs' in prev_progress and (not isinstance(detail_payload, dict) or 'outputs' not in detail_payload):
                    merged['outputs'] = prev_progress['outputs']
                e['activity_progress'] = copy.deepcopy(merged)
                e['activity_progress_at'] = now
            if isinstance(detail_payload, dict) and 'outputs' in detail_payload:
                if prev_progress.get('outputs') != detail_payload['outputs']:
                    progress_changed = True
                e.setdefault('activity_progress', {})['outputs'] = copy.deepcopy(detail_payload['outputs'])
                e['activity_progress_at'] = now
            if progress_changed or source != 'monitor' or first_progress:
                run['last_activity_at'] = now
        if matched:
            for index,notice in enumerate(notices):enqueue(self.store,run,'transition:'+e['id']+':'+report['report_id']+':'+str(index),notice,task['id'],e['id'])
            self.apply_hooks(run,task,'transition',detail)
        receipt = {'accepted': matched, 'task_id': task['id'], 'execution_id': e['id'], 'state': target,
                   'report_id': report['report_id']}
        if target == 'completed' and matched:
            receipt['completed'] = task['id']
        if route_firings and matched:
            receipt['routes'] = route_firings
        if not matched:
            receipt['issue'] = e['error']
        report_entry = {'fingerprint': fingerprint, 'receipt': receipt}
        if routine_progress:
            report_entry['ephemeral'] = True
        reports[report['report_id']] = report_entry
        if routine_progress:
            ephemeral_keys = [k for k, v in reports.items() if isinstance(v, dict) and v.get('ephemeral')]
            excess = len(ephemeral_keys) - MAX_EPHEMERAL_REPORTS
            for old_key in ephemeral_keys[:max(0, excess)]:
                reports.pop(old_key, None)
        if e.get('worker_active'):
            e['call_reported'] = True
        return receipt

    def block_retry(self, run, e, message):
        retry = e.get('retry', {})
        if retry.get('status') == 'pending':
            retry.update(status='blocked', error=message)
            e['error'] = message
            run['tasks'][e['task_id']]['status'] = 'fault'
            Store.log(run, 'retry_blocked', message, e['id'], {'report_id': retry['report_id']})

    def apply_retries(self, run):
        from loop_anything.interfaces.agent_tasks import change_task_in_run
        for e in run['executions']:
            retry = e.get('retry', {})
            if retry.get('status') != 'pending':
                continue
            task = run['tasks'][e['task_id']]
            if task.get('execution_id') != e['id'] or task['status'] != 'retrying':
                retry['status'] = 'superseded'
                continue
            if e.get('worker_active') or not scope_available(run, task['id']):
                continue
            try:
                self.check_budget(run, task)
                change_task_in_run(run, {'task_id': task['id'], 'operation': 'retry',
                    'parameters': retry['parameters'], 'reason': 'Lifecycle transition: ' + retry['report_id']}, {'kind': 'engine'})
            except Invalid as exc:
                self.block_retry(run, e, str(exc))
                continue
            retry.update(status='applied', applied_at=time.time(), task_revision=task.get('revision'))
            Store.log(run, 'retry_applied', 'Same Task scheduled for another attempt', e['id'],
                      {'report_id': retry['report_id'], 'task_id': task['id'], 'task_revision': task.get('revision')})

    def submit(self, run_id, execution_id, token, envelope):
        with self.store.edit(run_id) as run:
            e = self.engine.execution(run, execution_id)
            if e['implementation']['kind'] == 'agent':
                raise Invalid('Submit Agent results with report_task')
            self.check_owner(run, e, token)
            self.report_in_run(run, e, {'event': 'completed', 'report_id': 'submit:' + digest(envelope), 'envelope': envelope}, 'submission')
        self.wake(run_id)

    def _capture_after_snapshot(self, run_id, e, implementation, observe, reconnect, before_file_snap, exit_error):
        if implementation['kind'] != 'agent' or observe or isinstance(exit_error, CommandNotStopped):
            return
        try:
            from loop_anything.packaging import file_snapshots
            if reconnect and file_snapshots.read_execution_snapshot(self.store, run_id, e['id'], 'after') is not None:
                return
            prior_snap = before_file_snap
            if prior_snap is None and reconnect:
                prior_snap = file_snapshots.read_execution_snapshot(self.store, run_id, e['id'], 'before')
            if prior_snap is not None:
                latest_run = self.store.get(
                    run_id, include_history=False, include_arrangements=False,
                    include_business_state=False, include_records=False,
                )
                latest_attempt = self.engine.execution(latest_run, e['id'])
                file_snapshots.capture_execution_snapshot(
                    self.store, latest_run, latest_attempt, 'after',
                    config=implementation, prior_snapshot=prior_snap,
                )
        except Exception:
            pass

    def _apply_result_in_run(self, run, e, implementation, observe, invocation, result):
        current = self.engine.execution(run, e['id'])
        if observe and (current.get('token') != e['token'] or monitor_ended(run, current)):
            self.report_in_run(
                run, current,
                {'event': 'monitor_return', 'report_id': invocation + ':return',
                 'detail': {'returncode': result.returncode, 'stdout': result.stdout[-1500:], 'stderr': result.stderr[-1500:]}},
                'monitor', stale=True,
            )
            return
        if implementation['kind'] == 'agent':
            if owner_for(run, e['token']):
                raise Invalid('Agent exited without calling finish')
            return  # Tool writes already committed; stdout is not a business result.
        # Direct tool reporting is authoritative; command stdout is its documented JSON result transport.
        if current.get('token') != e['token'] or current['status'] in END | {'fault'}:
            return
        self.check_owner(run, current, e['token'])
        reported = current.get('call_reported', False)
        envelope = None
        passive_external = is_passive_external(implementation)
        if not reported and result.stdout.strip():
            if passive_external:
                try:
                    envelope = json.loads(result.stdout)
                except json.JSONDecodeError:
                    envelope = None
            else:
                envelope = json.loads(result.stdout)
        if envelope is not None:
            if not isinstance(envelope, dict):
                raise Invalid('Script response must be an object')
            report = dict(envelope, report_id=envelope.get('report_id', invocation))
            self.report_in_run(run, current, report, 'monitor' if observe else 'script')
        elif not reported and not passive_external:
            raise Invalid('Program exited without reporting a result')
        if observe and current['status'] == 'executing' and current.get('call_reported'):
            # A replay acknowledges a prior report; checking is over but its business state stays unchanged.
            current.update(status='waiting', wake_at=time.time() + current.get('poll_after', 10))
            run['tasks'][e['task_id']]['status'] = 'waiting'
        if implementation['kind'] == 'command' and current['status'] not in END | {'fault'}:
            raise Invalid('Program exited before completing its task')
        if passive_external and current['status'] not in END | {'fault'} and current.get('lifecycle_state') not in TERMINAL:
            self._enter_passive_waiting(run, current, run['tasks'][e['task_id']])
        elif implementation['kind'] == 'external' and not current.get('external_id') and current['status'] not in END | {'fault'}:
            raise Invalid('Submitter exited without an external task ID or result')

    def _handle_error_in_run(self, run, e, implementation, observe, invocation, exc):
        current = self.engine.execution(run, e['id'])
        if observe and not isinstance(exc, CommandNotStopped) and (current.get('token') != e['token'] or monitor_ended(run, current)):
            self.report_in_run(run, current, {'event': 'check_error', 'report_id': invocation + ':error', 'detail': {'message': str(exc)}}, 'monitor', stale=True)
            return
        if isinstance(exc, CommandNotStopped):
            self.block_retry(run, current, 'Process stop is unconfirmed; inspect before retry: ' + str(exc))
        if isinstance(exc, CommandStartError) or implementation['kind'] == 'agent':
            current['failure_kind'] = 'command_start' if isinstance(exc, CommandStartError) else 'agent_command'
            Store.log(run, current['failure_kind'], str(exc), e['id'], {'cwd': implementation.get('cwd'), 'command': implementation.get('command')})
        if implementation['kind'] == 'agent' and not owner_for(run, e['token']):
            Store.log(run, 'agent_exit_error', str(exc), e['id'])
            return
        if current.get('token') == e['token'] and current['status'] not in ('cancelled', 'stale') and run['status'] not in ('completed', 'terminated'):
            if observe and current.get('call_reported') and not isinstance(exc, CommandNotStopped):
                if current['status'] == 'executing':
                    current.update(status='waiting', wake_at=time.time() + current.get('poll_after', 10))
                    run['tasks'][e['task_id']]['status'] = 'waiting'
            elif current['status'] not in ('completed', 'fault') and not (current.get('external_id') and not observe):
                self.report_in_run(
                    run, current,
                    {'event': 'check_error' if observe else 'process_error',
                     'report_id': invocation + ':error', 'detail': {'message': str(exc)}},
                    'engine',
                    retry_check_error=not isinstance(exc, CommandNotStopped),
                )
            if isinstance(exc, CommandNotStopped):
                self.block_retry(run, current, 'Process stop is unconfirmed; inspect before retry: ' + str(exc))
            Store.log(run, 'process_error', str(exc), e['id'], {'observing': observe, 'result_preserved': current['status'] == 'completed'})
            if implementation['kind'] == 'agent':
                owner = owner_for(run, e['token'])
                if owner:
                    if isinstance(exc, CommandNotStopped):
                        owner['recovery_required'] = True
                    if owner.get('scope_task') is None:
                        run['attention_error'] = str(exc)

    def _finalize_in_run(self, run, e, snapshot, invocation, exit_error):
        current = self.engine.execution(run, e['id'])
        if current.get('worker_active') == invocation and not isinstance(exit_error, CommandNotStopped):
            current.pop('worker_active', None)
            current.pop('call_reported', None)
        if e['implementation']['kind'] == 'agent':
            owner = owner_for(run, e['token'])
            if owner and not owner.get('recovery_required') and not isinstance(exit_error, CommandNotStopped):
                release_in_run(run, e['token'])
            if not owner_for(run, e['token']):
                previous = owner_for(snapshot, e['token'])
                if previous and not self.engine.stopping.is_set():
                    agent_exited(run, self, exit_error, previous.get('scope_task'))

    def _record_lost_execution(self, run_id, e, snapshot, implementation, observe, invocation, exit_error):
        previous = owner_for(snapshot, e['token']) if implementation['kind'] == 'agent' and e.get('token') else None
        meta = {
            'execution_id': e['id'],
            'observe': bool(observe),
            'token_digest': digest(e['token']) if e.get('token') else '',
            'stopped': not isinstance(exit_error, CommandNotStopped),
            'had_owner': previous is not None,
            'scope_task': previous.get('scope_task') if previous else None,
            'had_error': exit_error is not None,
        }
        recovery_guardian.record(
            self.store.filename,
            'sqlite_writer_busy',
            receipt=('execution', run_id, invocation, json.dumps(meta, sort_keys=True, separators=(',', ':'))),
        )

    def reconcile_execution_in_run(self, run, *, execution_id, invocation, observe, token_digest, stopped,
                                   had_owner, scope_task, had_error, now):
        current = next((item for item in run.get('executions', []) if item['id'] == execution_id), None)
        if current is None:
            return
        active = current.get('worker_active')
        if active and active != invocation:
            return
        was_active = active == invocation
        token_matches = bool(token_digest and current.get('token') and digest(current['token']) == token_digest)
        owner = next(
            (o for o in run.get('agent_sessions', []) if token_digest and o.get('token') and digest(o['token']) == token_digest),
            None,
        )
        had_live_owner = owner is not None
        if observe:
            if stopped:
                if was_active:
                    current.pop('worker_active', None)
                    current.pop('call_reported', None)
                if (
                    current['status'] == 'executing'
                    and token_matches
                    and not monitor_ended(run, current)
                    and current.get('external_id')
                    and current['implementation'].get('observe')
                    and not current.get('observation_error')
                ):
                    current.update(status='waiting', wake_at=now)
                    run['tasks'][current['task_id']]['status'] = 'waiting'
                    Store.log(
                        run, 'observation_deferred',
                        'Observation deferred after local SQLite write lock timeout; retrying check',
                        current['id'],
                        {'external_id': current.get('external_id'), 'invocation_id': invocation},
                    )
                return
            msg = 'Monitor process stop is unconfirmed after local SQLite write lock timeout; inspect before retry'
            self.block_retry(run, current, msg)
            if current['status'] not in ('completed', 'fault') and token_matches and not monitor_ended(run, current):
                self.report_in_run(
                    run, current,
                    {'event': 'check_error', 'report_id': invocation + ':sqlite-busy', 'detail': {'message': msg}},
                    'engine', retry_check_error=False,
                )
            return
        if stopped:
            if was_active:
                current.pop('worker_active', None)
                current.pop('call_reported', None)
            msg = 'Local SQLite write lock timeout; execution outcome was not saved and was not replayed'
            if current['status'] == 'executing' and token_matches and run['status'] not in ('completed', 'terminated'):
                self.report_in_run(
                    run, current,
                    {'event': 'process_error', 'report_id': invocation + ':sqlite-busy', 'detail': {'message': msg}},
                    'engine',
                )
                self.block_retry(run, current, msg)
                if owner and not owner.get('recovery_required'):
                    release_in_run(run, owner['token'])
                    owner = None
                revoke_execution_token(current)
                if had_owner and not (owner and owner.get('recovery_required')):
                    agent_exited(run, self, msg, scope_task)
            else:
                if owner and not owner.get('recovery_required'):
                    release_in_run(run, owner['token'])
                    owner = None
                if had_owner and (was_active or had_live_owner) and not (owner and owner.get('recovery_required')):
                    agent_exited(run, self, msg if had_error else None, scope_task)
            return
        msg = 'Process stop is unconfirmed after local SQLite write lock timeout; inspect before retry'
        self.block_retry(run, current, msg)
        if current['status'] == 'executing' and token_matches and run['status'] not in ('completed', 'terminated'):
            self.report_in_run(
                run, current,
                {'event': 'process_error', 'report_id': invocation + ':sqlite-busy', 'detail': {'message': msg}},
                'engine',
            )
            self.block_retry(run, current, msg)
        if owner:
            owner['recovery_required'] = True
            if owner.get('scope_task') is None:
                run['attention_error'] = msg

    def execute(self, run_id, e, snapshot, observe=False, invocation=None, reconnect=False):
        from loop_anything.runtime.executors import RemotePending
        from loop_anything.runtime.agent_prompt import DEFAULTS, process_prompt
        implementation = self.engine.implementation(e['implementation'])
        if observe and not implementation.get('observe'):
            return
        exit_error = None
        deferred = False
        requeue_remote = False
        cleaned_up = False
        lost_receipt_recorded = False
        after_snapshot_captured = False
        before_file_snap = None
        invocation = invocation or uid('call')
        try:
            if reconnect:
                # finish may already have released the scope before the service stopped.
                # The existing process needs its receipt, not a newly constructed prompt.
                request_text=self.engine.executors.get(invocation)['payload'].get('prompt','')
            elif implementation['kind'] == 'agent':
                context = task_context(self.store, snapshot, e, getattr(self.engine, 'platform_url', None),
                                       owner_for(snapshot, e['token']).get('scope_task'))
                template = DEFAULTS['routing' if context.get('flow_trigger') else 'task']
                request_text = process_prompt(implementation, context, implementation.get('prompt', template))
            else:
                from loop_anything.runtime.shared_resources import resolve as resolve_resources
                node = timelines.node_for_attempt(snapshot, e)
                _, handbook = timelines.resources_for_attempt(snapshot, e)
                platform_url = getattr(self.engine, 'platform_url', None)
                tool_url = (platform_url.rstrip('/') + '/api/tools') if isinstance(platform_url, str) and platform_url.strip() else None
                request = {'workspace_id':self.engine.workspace_id,'run_id': run_id, 'execution_id': e['id'], 'task_id': e['task_id'], 'token': e['token'],
                           'attempt': e['attempt'], 'task_revision': e.get('task_revision'),
                           'inputs': e['inputs'], 'parameters': e['parameters'], 'external_id': e.get('external_id'),
                           'timeline': _slim_timeline_for_script(snapshot), 'handbook': handbook,
                           'node_instructions': node.get('instructions', ''), 'output_contract': node['outputs'],
                           'resources': resolve_resources(self.store, node),
                           'platform_url': platform_url,
                           'tool_url': tool_url,
                           'wait_timeout': implementation.get('wait_timeout'),
                           'report_client': str(platform_skill_directory() / 'scripts/report.py'),
                           'lifecycle': lifecycle_definition(implementation), 'state': e.get('lifecycle_state'),
                           'invocation_id': invocation, 'observing': observe}
                request_text = process_prompt(implementation,request)
            if not reconnect:
                # A queued worker must recheck its ownership before launching a command.
                with self.store.edit(run_id) as current_run:
                    current = self.engine.execution(current_run, e['id'])
                    if observe and (current.get('token') != e['token'] or monitor_ended(current_run, current) or current.get('observation_error')):
                        Store.log(current_run, 'monitor_skipped', 'Queued monitor no longer applies', e['id'])
                        deferred = True
                        return
                    self.check_owner(current_run, current, e['token'])
                    current['worker_active'] = invocation
                    current['call_reported'] = False
                    if observe:
                        current['last_observed_at'] = time.time()
                        current['observation_count'] = current.get('observation_count', 0) + 1
                    if current.get('started_at') is None:
                        current['started_at'] = time.time()
                    if implementation['kind'] == 'agent':
                        current['prompt_text'] = mask_prompt(request_text, e['token'])
            session = None
            if implementation['kind'] == 'agent':
                session = self.engine.terminals.attach(invocation,[e['token']]) if reconnect else self.engine.terminals.create(run_id, e['id'], invocation, implementation.get('terminal', False), [e['token']])
                from loop_anything.runtime.native_sessions import configure_capture
                native=e.get('assistance_resume',{}).get('native_session')
                if reconnect:
                    native=native or e.get('native_session')
                    if not native:
                        from loop_anything.runtime.native_sessions import provider_for
                        saved=self.engine.executors.get(invocation)['payload']
                        if saved.get('native_id'):native={'provider':provider_for(implementation),'id':saved['native_id']}
                configure_capture(self.store, run_id, e['id'], session, implementation,native)
                if reconnect:session.on_started=None
                def session_state():
                    if e.get('assistance_resume') and session.doc.get('native_session_error'):return 'revoked'
                    st = self.store.execution_status(run_id, e['id'])
                    if not owner_for(st, e['token']):
                        return 'finished'
                    if st['status'] == 'terminated' or st['execution'].get('token') != e['token']:
                        return 'revoked'
                session.check = session_state
            if implementation['kind'] == 'agent' and not reconnect and not observe:
                try:
                    from loop_anything.packaging import file_snapshots
                    before_file_snap = file_snapshots.capture_execution_snapshot(
                        self.store, snapshot, e, 'before', config=implementation,
                    )
                except Exception:
                    before_file_snap = None
            if implementation.get('executor'):
                from loop_anything.runtime.executors import run as remote_run
                result=remote_run(self.engine,implementation,implementation['observe'] if observe else implementation['command'],
                    request_text,implementation.get('timeout',None if implementation['kind']=='agent' else 60),implementation.get('cwd'),
                    self.engine.stopping,session,invocation,{'kind':'task','run_id':run_id,'execution_id':e['id'],'observe':observe})
            else:
                result = run_command(implementation['observe'] if observe else implementation['command'], request_text,
                                     implementation.get('timeout', None if implementation['kind'] == 'agent' else 60), implementation.get('cwd'),
                                     stop=self.engine.stopping if implementation['kind'] == 'agent' else None, context=implementation.get('_prompt_context'), **({'session': session} if session else {}))
            if e.get('assistance_resume') and session.doc.get('native_session_error'):raise Invalid(session.doc['native_session_error'])
            if result.returncode:
                raise Invalid('Handler failed: ' + (result.stdout if implementation.get('terminal') else result.stderr)[-1500:])
            if not after_snapshot_captured:
                self._capture_after_snapshot(run_id, e, implementation, observe, reconnect, before_file_snap, None)
                after_snapshot_captured = True
            with self.store.edit(run_id) as run:
                self._apply_result_in_run(run, e, implementation, observe, invocation, result)
                self._finalize_in_run(run, e, snapshot, invocation, None)
            cleaned_up = True
        except RemotePending:
            deferred = True
        except Exception as exc:
            if recovery.sqlite_busy(exc):
                if reconnect and not cleaned_up:
                    requeue_remote = True
                    raise
                self._record_lost_execution(run_id, e, snapshot, implementation, observe, invocation, exit_error)
                lost_receipt_recorded = True
                return
            exit_error = exc
            if implementation.get('executor') and self.engine.stopping.is_set() and isinstance(exc, CommandNotStopped):
                deferred = True
                return  # The same durable remote call is reattached after service restart.
            if not after_snapshot_captured:
                self._capture_after_snapshot(run_id, e, implementation, observe, reconnect, before_file_snap, exit_error)
                after_snapshot_captured = True
            try:
                with self.store.edit(run_id) as run:
                    self._handle_error_in_run(run, e, implementation, observe, invocation, exc)
                    self._finalize_in_run(run, e, snapshot, invocation, exit_error)
                cleaned_up = True
            except sqlite3.OperationalError as busy:
                if not recovery.sqlite_busy(busy):
                    raise
                if reconnect and not cleaned_up:
                    requeue_remote = True
                    raise
                self._record_lost_execution(run_id, e, snapshot, implementation, observe, invocation, exit_error)
                lost_receipt_recorded = True
                return
        finally:
            if not deferred and not requeue_remote:
                if not cleaned_up and not lost_receipt_recorded:
                    if not after_snapshot_captured:
                        self._capture_after_snapshot(run_id, e, implementation, observe, reconnect, before_file_snap, exit_error)
                        after_snapshot_captured = True
                    try:
                        with self.store.edit(run_id) as run:
                            self._finalize_in_run(run, e, snapshot, invocation, exit_error)
                        cleaned_up = True
                    except sqlite3.OperationalError as busy:
                        if not recovery.sqlite_busy(busy):
                            raise
                        if reconnect and not cleaned_up:
                            requeue_remote = True
                            raise
                        self._record_lost_execution(run_id, e, snapshot, implementation, observe, invocation, exit_error)
                        lost_receipt_recorded = True
                if implementation.get('executor') and not requeue_remote and not lost_receipt_recorded:
                    try:
                        self.engine.executors.applied(invocation)
                    except Invalid:
                        pass
                    except sqlite3.OperationalError as busy:
                        if not recovery.sqlite_busy(busy):
                            raise
                        recovery_guardian.record(
                            self.store.filename,
                            'sqlite_writer_busy',
                            receipt=('executor_ack', run_id, invocation, ''),
                        )
                        lost_receipt_recorded = True
                if not self.engine.stopping.is_set() and not requeue_remote and (cleaned_up or not lost_receipt_recorded):
                    self.wake(run_id)

    def deliver(self, run_id, notification, snapshot):
        from loop_anything.runtime.notifications import NotificationNotSent, RETRY_BACKOFF_SECONDS, deliver_command
        configuration_error = False
        not_sent_error = False
        try:
            if notification['route'] == 'workspace':
                receipt = {'delivered': True, 'channel': 'workspace', 'reference': notification['id']}
            else:
                adapter = notification.get('sender', {})
                if not (adapter.get('command') or adapter.get('webhook_url')):
                    raise NotificationConfigurationError('No notification transport configured')
                task = snapshot['tasks'].get(notification.get('tasks'), {})
                payload = {k: v for k, v in notification.items() if k not in ('sender', 'token')}
                timeline_id = snapshot.get('timeline_id', '')
                task_node = timelines.node_for_task(snapshot, task) if task else {}
                payload.update(run_id=run_id, timeline_id=timeline_id, title=snapshot['title'], run_status=snapshot['status'],
                               task_label=task_node.get('label', ''),
                               task_status=task.get('status', ''))
                from urllib.parse import quote
                from loop_anything.runtime import work as work_runtime
                base = work_runtime.resolve_shareable_web_url(self.store, engine=self.engine, shareable_only=True)
                if base:
                    msg_text = str(notification.get('message') or '')
                    task_id = notification.get('tasks')
                    if notification.get('format') == 'lockscreen' or notification.get('lockscreen_text'):
                        candidate_web = f"{base}/#work/timelines/{quote(timeline_id, safe='')}" if timeline_id else f"{base}/#run/{quote(run_id, safe='')}"
                    elif task_id:
                        candidate_web = f"{base}/#run/{quote(run_id, safe='')}/task/{quote(task_id, safe='')}"
                    elif timeline_id:
                        candidate_web = f"{base}/#work/timelines/{quote(timeline_id, safe='')}"
                    else:
                        candidate_web = f"{base}/#run/{quote(run_id, safe='')}"
                    if candidate_web not in msg_text and f"/#work/timelines/{quote(timeline_id, safe='')}" not in msg_text and f"/#run/{quote(run_id, safe='')}" not in msg_text:
                        payload['web_url'] = candidate_web
                    tags = (snapshot.get('timeline') or {}).get('tags') or []
                    if not (notification.get('format') == 'lockscreen' or notification.get('lockscreen_text')) and isinstance(tags, list) and tags and isinstance(tags[0], str) and tags[0].strip():
                        candidate_cmp = f"{base}/#work/compare?tag={quote(tags[0].strip(), safe='')}"
                        if candidate_cmp not in msg_text and '/#work/compare' not in msg_text:
                            payload['compare_url'] = candidate_cmp
                payload['outlet']={k:adapter[k] for k in ('channel','identity','destination') if k in adapter}
                receipt = deliver_command(adapter,payload,run_command)
            error = None
        except Exception as exc:
            receipt, error = None, str(exc)
            configuration_error = isinstance(exc, NotificationConfigurationError)
            not_sent_error = isinstance(exc, NotificationNotSent)
        with self.store.edit(run_id) as run:
            row = next(n for n in run['notifications'] if n['id'] == notification['id'])
            if row.get('token') != notification['token'] or row['status'] != 'sending':
                return
            attempt_idx = max(0, int(row.get('attempt', 1)) - 1)
            if configuration_error:
                row.update(status='waiting_configuration', receipt=None, error=error, retryable_not_sent=True)
            elif not_sent_error and attempt_idx < len(RETRY_BACKOFF_SECONDS):
                row.update(status='pending', receipt=None, error=error, retryable_not_sent=True,
                           next_retry_at=time.time() + RETRY_BACKOFF_SECONDS[attempt_idx])
            elif error:
                row.update(status='fault', receipt=None, error=error,
                           retryable_not_sent=False,
                           delivery_outcome='not_sent_exhausted' if not_sent_error else 'delivery_unknown')
            else:
                row.update(status='delivered', receipt=receipt, error=None, retryable_not_sent=False)
            Store.log(run, 'notification_' + row['status'], row['message'], detail={'id': row['id'], 'route': row['route'], 'receipt': receipt, 'error': error})

    def change_settings(self, run_id, revision, change, operator_token=None):
        with self.store.edit(run_id) as run:
            self.change_settings_in_run(run, revision, change, operator_token)
        return self.store.get(run_id)

    def change_settings_in_run(self, run, revision, change, operator_token=None):
        guard_write(run, operator_token)
        if set(change) & SEMANTIC_FIELDS:
            raise Invalid('Use manage_timeline(action=update) for objective/constraints and follow its check notice')
        allowed = SEMANTIC_FIELDS | ENDING_FIELDS | {'hooks', 'bindings', 'fallback_node', 'global_agent_node', 'notification_command', 'notification_route', 'pre_burn_gate'}
        if set(change) - allowed:
            raise Invalid('Unknown Programmable Timeline field')
        if run['status'] in ('completed', 'terminated'):
            raise Conflict('Run ended')
        if revision != run['settings']['revision']:
            raise Conflict('Programmable Timeline revision changed')
        if 'pre_burn_gate' in change and change['pre_burn_gate'] is not None:
            validate_pre_burn_gate(change['pre_burn_gate'], run['loop_definition']['nodes'])
        before = copy.deepcopy(run['settings'])
        candidate = dict(before, **copy.deepcopy(change))
        validate_settings(candidate)
        validate_bindings(run['loop_definition'], run['implementations'], candidate.get('bindings', {}))
        candidate['fallback_node'] = candidate.get('fallback_node') or None
        validate_fallback(run['loop_definition'], run['implementations'], candidate['fallback_node'])
        from loop_anything.runtime.timeline_model import validate_global_agent
        validate_global_agent(run['loop_definition'], run['implementations'], candidate.get('global_agent_node'))
        seen = set()
        for hook in candidate['hooks']:
            if not hook.get('id') or hook['id'] in seen:
                raise Invalid('Hook IDs must be unique')
            seen.add(hook['id'])
            if hook.get('action') not in ('pause', 'notify', 'signal', 'soft_gate') or hook.get('phase') not in ('before', 'after', 'transition') or hook.get('frequency') not in ('once', 'always'):
                raise Invalid('Invalid hook action/phase/frequency')
            if hook['action']=='signal' and not (isinstance(hook.get('name'),str) and hook['name'].strip()):raise Invalid('Signal hook needs a name')
            if hook['action'] == 'notify':
                validate_notice({'message':hook.get('message') or 'Task notification','route':hook.get('route','default')})
            for field in ('event','from','to'):
                if field in hook and not isinstance(hook[field],str):raise Invalid('Hook transition selectors must be text')
            if hook['action'] in ('pause', 'soft_gate') and hook['phase'] != 'before':
                raise Invalid('Pause and soft gates run before dispatch; choose the downstream node')
            if hook['action'] == 'soft_gate' and 'seconds' in hook and (type(hook['seconds']) not in (int, float) or not math.isfinite(hook['seconds']) or hook['seconds'] <= 0):
                raise Invalid('soft_gate seconds must be positive')
            if not isinstance(hook.get('target'), dict) or set(hook['target']) - {'node', 'tasks'} or not hook['target']:
                raise Invalid('Hook needs node or tasks target')
            if not all(isinstance(v, str) and v for v in hook['target'].values()):
                raise Invalid('Hook target IDs must be nonempty strings')
            if hook['target'].get('node') and hook['target']['node'] not in run['loop_definition']['nodes']:
                raise Invalid('Unknown hook node')
        candidate['revision'] += 1
        if 'notification_route' in change or 'notification_command' in change:run.pop('notification_conversation_id',None)
        run['settings'] = candidate
        if before.get('fallback_node') != candidate['fallback_node']:
            for task in run['tasks'].values():
                if task['origin'].get('fallback') and task['status'] in PENDING and not task.get('execution_id'):
                    task['status'] = 'cancelled'
        Store.log(run, 'settings', 'Programmable Timeline changed', detail={'before': before, 'after': candidate})

    def command(self, run_id, action, execution_id=None, hook_firing=None, notification_id=None,
                operator_token=None, parameters=None):
        with self.store.edit(run_id) as run:
            self.command_in_run(run, action, execution_id, hook_firing, notification_id, operator_token, parameters=parameters)
        return self.store.get(run_id)

    def command_in_run(self, run, action, execution_id=None, hook_firing=None, notification_id=None, operator_token=None, parameters=None):
        guard_write(run, operator_token)
        if action == 'retry_notification':
            row = next((n for n in run['notifications'] if n['id'] == notification_id), None)
            if row is None:
                raise Invalid('Unknown notification_id')
            if row['status'] not in ('fault', 'delivery_unknown') and not waiting_configuration(row):
                raise Conflict('Notification is not failed')
            if not (row.get('sender',{}).get('command') or row.get('sender',{}).get('webhook_url')) and row['route']!='workspace':row.pop('sender',None)
            row.pop('next_retry_at', None)
            row['status'] = 'pending'
            return
        if run['status'] in ('completed', 'terminated'):
            raise Conflict('Run ended')
        if action in ('pause', 'resume', 'terminate'):
            run['status'] = {'pause': 'paused', 'resume': 'running', 'terminate': 'terminated'}[action]
            if action == 'pause':
                now_ts = time.time()
                for f in run.get('hook_firings') or []:
                    if f.get('status') == 'held' and f.get('action') == 'soft_gate':
                        f['paused_at'] = now_ts
            if action == 'resume':
                now_ts = time.time()
                run['agent_failures'] = 0
                for f in run.get('hook_firings') or []:
                    if f.get('status') == 'held':
                        paused_at = f.pop('paused_at', None)
                        if paused_at is not None and f.get('action') == 'soft_gate' and isinstance(f.get('expires_at'), (int, float)):
                            f['expires_at'] = float(f['expires_at']) + max(0.0, now_ts - float(paused_at))
                for task in run['tasks'].values():
                    task.pop('agent_failures', None)
            if action == 'terminate':
                for e in run['executions']:
                    if e.get('retry', {}).get('status') == 'pending':
                        e['retry']['status'] = 'superseded'
                for tasks in run['tasks'].values():
                    if tasks['status'] not in END:
                        tasks['status'] = 'cancelled'
                        if tasks['execution_id']:
                            self.engine.execution(run, tasks['execution_id']).update(status='cancelled')
                            revoke_execution_token(self.engine.execution(run, tasks['execution_id']))
        elif action in ('release_gate', 'adjust_gate'):
            if hook_firing:
                firing = next(
                    (f for f in run['hook_firings'] if f['id'] == hook_firing or f.get('ref') == hook_firing or (f.get('tasks') == hook_firing and f['status'] == 'held')),
                    None,
                )
            else:
                firing = next((f for f in reversed(run['hook_firings']) if f['status'] == 'held' and f.get('action') in ('soft_gate', 'pause')), None)
            if firing is None:
                raise Invalid('Unknown hook_firing')
            if firing['status'] != 'held':
                raise Conflict('Gate is not held')
            if isinstance(parameters, dict) and parameters:
                task = run['tasks'].get(firing.get('tasks'))
                if task is None:
                    raise Invalid('Unknown gated task')
                old_rev = task.get('revision', 1)
                self._update_gated_task_parameters(run, task, parameters)
                if task.get('revision', 1) != old_rev and firing.get('action') == 'soft_gate':
                    firing['id'] = f"{firing['hook']}:{task['id']}:r{task['revision']}"
                firing['recipe_diff'] = [f'{k}={v}' for k, v in (task['spec'].get('parameters') or {}).items()
                                         if k != 'rationale' and isinstance(v, (str, int, float, bool))][:4]
            if action == 'release_gate':
                firing.update(status='released', released_at=time.time())
                firing.pop('paused_at', None)
                if firing.get('action') == 'soft_gate' and run.get('status') == 'paused':
                    run['status'] = 'running'
                    run['agent_failures'] = 0
        elif action == 'retry':
            e = self.engine.execution(run, execution_id)
            if run['tasks'][e['task_id']].get('execution_id') != execution_id:
                raise Conflict('Only the current execution can be retried')
            from loop_anything.interfaces.agent_tasks import change_task_in_run
            change_task_in_run(run, {'task_id': e['task_id'], 'operation': 'retry', 'reason': 'User requested retry after checking side effects'}, owner_for(run, operator_token))
        else:
            raise Invalid('Unknown command')
        Store.log(run, action, 'Timeline command: ' + action, execution_id, {'gate': hook_firing})

    def recover(self, run):
        # Terminal recovery already marked unknown processes interrupted. Preserve
        # their Task claims even when finish released the Agent identity earlier.
        with self.store.connection() as db:
            sessions = {row['execution_id']: row['id'] for row in db.execute(
                'SELECT id, execution_id, document FROM execution_sessions WHERE run_id=? ORDER BY rowid', (run['id'],))
                if json.loads(row['document'])['state'] in ('starting', 'running', 'interrupted')}
        remote={j['metadata'].get('execution_id') for j in getattr(self.engine,'remote_claims',{}).values() if j['metadata'].get('run_id')==run['id']}
        for attempt in run['executions']:
            if attempt['id'] in remote:continue
            if attempt.get('worker_active'):
                self.block_retry(run, attempt, 'Engine interrupted while process was active; verify stopped before retry')
            if attempt['id'] in sessions:attempt['worker_active'] = sessions[attempt['id']]
            else:attempt.pop('worker_active', None)
            attempt.pop('call_reported', None)
        for owner in run.get('agent_sessions', []):
            if owner.get('execution_id') and owner['execution_id'] not in remote:
                primary = self.engine.execution(run, owner['execution_id'])
                if primary['implementation'].get('command') or owner.get('resume_session'):
                    owner['recovery_required'] = True
        for e in run['executions']:
            if e['id'] in remote:continue
            if e['status'] == 'waiting' and is_passive_external(e['implementation']):
                e.pop('poll_after', None)
                if e.get('wait_deadline') is not None:
                    e['wake_at'] = e['wait_deadline']
                else:
                    e.pop('wake_at', None)
                continue
            if e['status'] == 'executing':
                if e['implementation']['kind'] == 'external' and e.get('external_id'):
                    if is_passive_external(e['implementation']):
                        self._enter_passive_waiting(run, e, run['tasks'][e['task_id']], reason='Recovered passive external execution')
                    else:
                        e.update(status='waiting', wake_at=0)
                        run['tasks'][e['task_id']]['status'] = 'waiting'
                else:
                    self.report_in_run(run, e, {'event': 'process_error', 'report_id': uid('recovery'),
                        'detail': {'message': 'Engine interrupted; inspect external effects before retry'}}, 'engine')
                    self.block_retry(run, e, 'Interrupted execution has unknown external effects; inspect before retry')
                    revoke_execution_token(e)
                Store.log(run, 'recovery', 'Recovered ' + e['task_id'], e['id'])
        for notification in run['notifications']:
            if notification['status'] == 'sending':
                notification.update(status='fault', error='Interrupted delivery: outcome unknown; retry with the same notification id')
