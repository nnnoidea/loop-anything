"""Built-in flow decisions reuse ordinary Task execution, sessions and writes.

Authors configure an Agent implementation and explicit event routes, never a
business node or an extra plan. Internal tasks keep decisions inspectable.
"""
import copy
from pathlib import Path

from loop_anything.runtime.model import Invalid, digest

NODE = '$flow_agent'
RECORD = '$flow_agent.decision'


def validate(config):
    if config is None:
        return
    from loop_anything.runtime.implementations import validate_implementation, check_parameters
    if not isinstance(config, dict) or config.get('kind') != 'agent':
        raise Invalid('flow_agent must be an Agent implementation or null')
    validate_implementation(config)
    check_parameters(config, {}, 'Flow Agent parameters')


def effective(config, root=None):
    implementation = copy.deepcopy(config)
    if root is not None and 'command' in implementation:
        cwd = Path(implementation.get('cwd', '.'))
        implementation['cwd'] = str(cwd if cwd.is_absolute() else Path(root) / cwd)
    return implementation


def materialize(run, root=None):
    """Derive an internal execution template in the Run snapshot only."""
    config = run['loop_definition'].get('flow_agent')
    if config is None:
        return
    run['loop_definition'] = copy.deepcopy(run['loop_definition'])
    run['implementations'] = copy.deepcopy(run['implementations'])
    bp = run['loop_definition']
    implementation = effective(config, root)
    bp['records'][RECORD] = {}
    bp['nodes'][NODE] = {
        'builtin': 'flow_agent', 'label': '流程决策',
        'instructions': '根据随任务提供的共同约束、路由规则、来源事件和证据决定下一步。'
                        '核对随附的任务安排和路由回执，复用已有安排；'
                        '用既有任务工具安排或调整工作，将决定、业务理由及证据引用完整提交到 decision。'
                        '完成后 finish。等待交给平台，不能用持续轮询代替等待。',
        'inputs': {'trigger': {'type': 'object'}},
        'outputs': {'decision': {'record_type': RECORD}},
        'details': [{'title': '流程决策', 'fields': [
            {'label': '结论', 'format': 'text', 'sources': [
                {'path': 'outputs.decision.conclusion'}, {'path': 'outputs.decision.summary'}, {'path': 'outputs.decision'}]},
            {'label': '下一步', 'format': 'text', 'sources': [{'path': 'outputs.decision.next_step'}]},
            {'label': '依据', 'format': 'folded', 'sources': [
                {'path': 'outputs.decision.reason'}, {'path': 'outputs.decision.rationale'}]},
        ]}],
    }
    run['implementations'][NODE] = {'options': {'default': implementation}, 'default': 'default'}


def prepare(run, execution, report, route, context):
    ident = 'flow-' + digest([execution['id'], report['report_id'], route['id']])[:24]
    source = run['tasks'][execution['task_id']]
    records = {name: {'record': destination['id'], 'revision': destination.get('expected_revision', 0) + 1}
               for name, destination in source['spec']['outputs'].items()} if report['event'] == 'completed' else {}
    trigger = {'task_id': source['id'], 'node_id': execution['node'], 'execution_id': execution['id'],
               'report_id': report['report_id'], 'route_id': route['id'], 'event': report['event'],
               'transition': copy.deepcopy(context['transition']), 'detail': copy.deepcopy(report.get('detail', {})),
               'records': records}
    if route.get('instructions'):
        trigger['instructions'] = route['instructions']
    spec = {'id': ident, 'node': NODE, 'inputs': {'trigger': {'literal': trigger}},
            'outputs': {'decision': {'id': ident + '.decision'}}, 'parent_id': source['id']}
    if 'round' in source['spec']:
        spec['round'] = source['spec']['round']
    origin = {'flow_agent': trigger, 'execution': execution['id'], 'route_id': route['id'], 'report_id': report['report_id']}
    if 'skill_path' in route:
        from loop_anything.runtime.timelines import resources_for_attempt
        origin.update(routing_skill=route['skill_path'], routing_package=resources_for_attempt(run, execution)[0])
    return spec, origin


def decisions(run, task_id):
    """Small navigable references; complete results remain in ordinary records."""
    return [{'task_id': task['id'], 'status': task['status'], 'execution_id': task.get('execution_id'),
             'trigger': task['origin']['flow_agent'], 'outputs': task['spec']['outputs']}
            for task in run['tasks'].values() if task.get('origin', {}).get('flow_agent', {}).get('task_id') == task_id]


def route_receipts(run, task_id, store=None):
    if store is not None and run.get('id'):
        with store.connection() as db:
            db.execute('BEGIN')
            persisted = store.route_receipts(db, run['id'], task_id)
        if persisted:
            return persisted
    return [h['detail'] for h in run.get('history', [])
            if h['kind'] in ('route_fired', 'route_skipped') and h['detail'].get('task_id') == task_id]
