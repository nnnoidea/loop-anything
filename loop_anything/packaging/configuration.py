"""Recipient-owned run configuration, outside immutable/shareable Loop packages."""
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from loop_anything.runtime.model import Invalid, Conflict
from loop_anything.runtime.implementations import options, validate_implementation, validate_bindings
from loop_anything.runtime import agent_models

TEMPLATE = 'config.example.json'
FIELDS = {'command', 'observe', 'cwd', 'timeout', 'wait_timeout', 'executor', 'dispatch', 'agent_cli', 'resume_command', 'terminal', 'model_flag'}


def template(document):
    return {
        '$comment': '接收方运行配置：inputs 填写此 Loop 使用的路径、外部服务地址等启动参数；bindings 选择已有候选；implementations 按 节点ID/候选ID 覆盖命令、工作目录或执行位置。空对象沿用包配置。只影响新 Run；凭据使用执行环境，不写入分享模板。',
        'inputs': {}, 'bindings': {},
        'implementations': {}, **({'flow_agent':{}} if document['loop_definition'].get('flow_agent') else {})}


def decode(raw):
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise Invalid('运行配置不是有效 JSON: ' + str(exc)) from exc
    if not isinstance(value, dict):
        raise Invalid('运行配置必须是 JSON 对象')
    return value


def path_for(database, key):
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', key):
        raise Invalid('Invalid Loop key for configuration')
    return Path(database).resolve().parent / 'loop-configs' / (key + '.json')


def read_file(document, root, filename):
    fallback = template(document)
    if root is not None and TEMPLATE in document.get('files', {}):
        fallback = decode((Path(root) / TEMPLATE).read_bytes())
    try:
        raw = filename.read_bytes()
    except FileNotFoundError:
        raw = None
    except OSError as exc:
        raise Invalid('Cannot read Loop configuration: ' + str(exc)) from exc
    result = {'path': str(filename), 'exists': raw is not None,
              'revision': hashlib.sha256(raw).hexdigest() if raw is not None else 'missing', 'template': fallback}
    try:
        result['config'] = decode(raw) if raw is not None else fallback
    except Invalid as exc:
        result.update(config=None, error=str(exc), raw=raw.decode('utf-8', errors='replace'))
    return result


def installed(database, key):
    from loop_anything.packaging.packages import load_installed
    document, root = load_installed(database, key)
    return document, root, read_file(document, root, path_for(database, key))


def patch(target, changes, label):
    if not isinstance(changes, dict) or set(changes) - FIELDS - {'clear', 'kind'}:
        raise Invalid(label + ': only execution settings and clear may be changed; keep workflow rules in the Loop')
    if 'kind' in changes and target and changes['kind'] != target['kind']:
        raise Invalid(label + ': choose another candidate instead of changing its execution kind')
    if not target and changes.get('kind') not in ('agent', 'command', 'external'):
        raise Invalid(label + ': a new execution candidate needs kind=agent, command or external')
    clear = changes.get('clear', [])
    if not isinstance(clear, list) or any(not isinstance(k, str) or k not in FIELDS for k in clear):
        raise Invalid(label + ': clear must name execution settings')
    if set(clear) & set(changes):
        raise Invalid(label + ': cannot clear and set the same field')
    result = copy.deepcopy(target)
    for name in clear:
        result.pop(name, None)
    result.update({k: copy.deepcopy(v) for k, v in changes.items() if k != 'clear'})
    if 'model_flag' in result:
        if result.get('kind') != 'agent':
            raise Invalid(label + ': model_flag belongs to Agent implementations only')
        agent_models.validate_model_flag(result['model_flag'])
    validate_implementation(result)
    return result


def _apply_skill_addendum(bp, addenda):
    from loop_anything.runtime.flow_agent import NODE as FLOW_NODE
    if not isinstance(addenda, dict):
        raise Invalid('运行配置 skill_addendum 必须是对象')
    allowed_nodes = set(bp['nodes']) | ({FLOW_NODE} if bp.get('flow_agent') else set())
    merged = dict(bp.get('skill_addendum') or {})
    for node_id, text in addenda.items():
        if not isinstance(node_id, str) or node_id not in allowed_nodes:
            raise Invalid('Unknown node in skill_addendum: ' + str(node_id))
        if text is None:
            merged.pop(node_id, None)
            continue
        if not isinstance(text, str) or '\x00' in text:
            raise Invalid('skill_addendum for ' + node_id + ' must be text')
        cleaned = text.strip()
        if cleaned:
            merged[node_id] = cleaned
        else:
            merged.pop(node_id, None)
    if merged:
        bp['skill_addendum'] = merged
    else:
        bp.pop('skill_addendum', None)


def apply(document, config):
    """Compose a Run snapshot. No mutation, online probes, shell expansion or inferred mapping."""
    allowed_keys = {'$comment', 'inputs', 'bindings', 'implementations', 'flow_agent', 'agent_models', 'skill_addendum'}
    if not isinstance(config, dict) or set(config) - allowed_keys:
        raise Invalid('运行配置仅支持 inputs、bindings、implementations、flow_agent、agent_models、skill_addendum 和 $comment')
    for field in ('inputs', 'bindings', 'implementations', 'flow_agent', 'skill_addendum'):
        if field in config and not isinstance(config[field], dict):
            raise Invalid('运行配置 ' + field + ' 必须是对象')
    result = copy.deepcopy(document)
    bp = result['loop_definition']
    bp['defaults'] = dict(bp.get('defaults', {}), **config.get('inputs', {}))
    candidates = result.setdefault('implementations', {})
    for node, changes in config.get('implementations', {}).items():
        if node not in bp['nodes'] or not isinstance(changes, dict):
            raise Invalid('Unknown node or invalid configuration: ' + node)
        available = options(candidates.get(node))
        for ident, fields in changes.items():
            if not isinstance(ident, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', ident):
                raise Invalid('Invalid configuration candidate ID')
            updated = patch(available.get(ident, {}), fields, node + '/' + ident)
            if node not in candidates:
                candidates[node] = {'options': {}}
            candidates[node]['options'][ident] = updated
    if config.get('flow_agent'):
        if not bp.get('flow_agent'):
            raise Invalid('Configure a decision route Agent in the Loop definition first')
        bp['flow_agent'] = patch(bp['flow_agent'],config['flow_agent'],'flow_agent')
    if 'agent_models' in config:
        agent_models.validate(result, config['agent_models'])
    if 'skill_addendum' in config:
        _apply_skill_addendum(bp, config['skill_addendum'])
    validate_bindings(bp, candidates, config.get('bindings', {}))
    return result


def apply_agent_executor(document, agent_executor, run_config=None):
    if agent_executor in (None, ''):
        return document
    if not isinstance(agent_executor, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', agent_executor):
        raise Invalid('executor must be an ID returned by executors(action=list)')
    result = copy.deepcopy(document)
    impl_overrides = (run_config or {}).get('implementations') if isinstance(run_config, dict) else None
    for node, entry in result.get('implementations', {}).items():
        node_overrides = impl_overrides.get(node) if isinstance(impl_overrides, dict) else None
        for ident, cand in options(entry).items():
            cand_override = node_overrides.get(ident) if isinstance(node_overrides, dict) else None
            cleared = isinstance(cand_override, dict) and 'executor' in (cand_override.get('clear') or [])
            if (cand.get('kind') == 'agent' and cand.get('command')
                    and not cand.get('executor') and not cand.get('dispatch') and not cleared):
                cand['executor'] = agent_executor
    flow = result['loop_definition'].get('flow_agent')
    flow_override = (run_config or {}).get('flow_agent') if isinstance(run_config, dict) else None
    flow_cleared = isinstance(flow_override, dict) and 'executor' in (flow_override.get('clear') or [])
    if (isinstance(flow, dict) and flow.get('kind') == 'agent' and flow.get('command')
            and not flow.get('executor') and not flow.get('dispatch') and not flow_cleared):
        flow['executor'] = agent_executor
    return result


def reconcile_run_overlay(document, base_config, overlay_config):
    """Prune stale node/candidate references from a Run's overlay when hot-updating a Loop."""
    if not overlay_config or not isinstance(overlay_config, dict):
        return None
    from loop_anything.runtime.flow_agent import NODE as FLOW_NODE
    base = apply(document, base_config or {})
    bp = base['loop_definition']
    candidates = base.setdefault('implementations', {})
    pruned = {}
    if '$comment' in overlay_config:
        pruned['$comment'] = copy.deepcopy(overlay_config['$comment'])
    if isinstance(overlay_config.get('inputs'), dict) and overlay_config['inputs']:
        pruned['inputs'] = copy.deepcopy(overlay_config['inputs'])
    if isinstance(overlay_config.get('implementations'), dict):
        impl_out = {}
        for node, changes in overlay_config['implementations'].items():
            if node not in bp['nodes'] or not isinstance(changes, dict):
                continue
            available = options(candidates.get(node))
            kept = {}
            for ident, fields in changes.items():
                if not isinstance(ident, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', ident):
                    continue
                try:
                    updated = patch(available.get(ident, {}), fields, node + '/' + ident)
                except Invalid:
                    continue
                kept[ident] = copy.deepcopy(fields)
                if node not in candidates:
                    candidates[node] = {'options': {}}
                candidates[node]['options'][ident] = updated
            if kept:
                impl_out[node] = kept
        if impl_out:
            pruned['implementations'] = impl_out
    if isinstance(overlay_config.get('flow_agent'), dict) and overlay_config['flow_agent'] and bp.get('flow_agent'):
        try:
            bp['flow_agent'] = patch(bp['flow_agent'], overlay_config['flow_agent'], 'flow_agent')
            pruned['flow_agent'] = copy.deepcopy(overlay_config['flow_agent'])
        except Invalid:
            pass
    if isinstance(overlay_config.get('bindings'), dict):
        bind_out = {
            node: ident for node, ident in overlay_config['bindings'].items()
            if node in bp['nodes'] and (ident is None or (isinstance(ident, str) and ident in options(candidates.get(node))))
        }
        if bind_out:
            pruned['bindings'] = bind_out
    if isinstance(overlay_config.get('skill_addendum'), dict):
        allowed_nodes = set(bp['nodes']) | ({FLOW_NODE} if bp.get('flow_agent') else set())
        add_out = {n: copy.deepcopy(v) for n, v in overlay_config['skill_addendum'].items() if n in allowed_nodes}
        if add_out:
            pruned['skill_addendum'] = add_out
    if isinstance(overlay_config.get('agent_models'), dict):
        am = overlay_config['agent_models']
        am_out = {}
        if 'default' in am:
            am_out['default'] = am['default']
        if isinstance(am.get('nodes'), dict):
            allowed_targets = {ident for ident, _, _ in agent_models.targets(base)}
            kept_nodes = {n: m for n, m in am['nodes'].items() if n in allowed_targets}
            if kept_nodes:
                am_out['nodes'] = kept_nodes
        if am_out:
            pruned['agent_models'] = am_out
    return pruned if (set(pruned) - {'$comment'}) else None


def effective(document, root, config, *, agent_model_default=None, run_config=None, agent_executor=None):
    from loop_anything.packaging.packages import effective_implementations, effective_definition
    if agent_executor is not None and not isinstance(agent_executor, str):
        raise Invalid('executor must be an ID returned by executors(action=list)')
    if agent_executor:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', agent_executor):
            raise Invalid('executor must be an ID returned by executors(action=list)')
    result = apply(document, config)
    bindings = copy.deepcopy(config.get('bindings', {}))
    models = copy.deepcopy(config.get('agent_models', {}))
    if run_config is not None:
        result = apply(result, run_config)
        bindings.update(copy.deepcopy(run_config.get('bindings', {})))
        validate_bindings(result['loop_definition'], result.get('implementations', {}), bindings)
        if 'agent_models' in run_config:
            rm = run_config['agent_models']
            if 'default' in rm:
                if rm['default'] is None:
                    models.pop('default', None)
                else:
                    models['default'] = rm['default']
            if 'nodes' in rm:
                target_nodes = models.setdefault('nodes', {})
                for node_id, model_name in rm['nodes'].items():
                    if model_name is None:
                        target_nodes.pop(node_id, None)
                    else:
                        target_nodes[node_id] = model_name
    if agent_executor:
        result = apply_agent_executor(result, agent_executor, run_config=run_config)
    if root is not None or models or agent_model_default is not None:
        agent_models.annotate(result, models, agent_model_default)
    return {'loop_definition': effective_definition(result),
            'implementations': effective_implementations(result, root),
            'bindings': bindings}


def read(store, key):
    document, root, saved = installed(store.filename, key)
    # Raw author configuration is useful when filling the recipient file; do not guess values.
    saved['targets'] = {'inputs': document['loop_definition'].get('defaults', {}),
                        'implementations': {n: {i: {k: v for k, v in c.items() if k in FIELDS}
                                               for i, c in options(entry).items()}
                                            for n, entry in ((n, document.get('implementations', {}).get(n)) for n in document['loop_definition']['nodes'])}}
    if document['loop_definition'].get('flow_agent'):
        saved['targets']['flow_agent'] = {k:v for k,v in document['loop_definition']['flow_agent'].items() if k in FIELDS}
    return saved


def read_models(store, key):
    document, _, saved = installed(store.filename, key)
    if saved.get('error'):
        raise Invalid(saved['error'])
    config = saved['config']
    return dict(agent_models.describe(apply(document, config), config.get('agent_models', {})),
                revision=saved['revision'])


def write_models(store, key, models, revision=None):
    _, _, saved = installed(store.filename, key)
    if saved.get('error'):
        raise Invalid(saved['error'])
    write(store, key, dict(saved['config'], agent_models=models), revision=revision)
    return read_models(store, key)


def write(store, key, config, revision=None):
    document, root, saved = installed(store.filename, key)
    if revision is not None and saved.get('revision') != revision:
        raise Conflict('Loop configuration changed; read_config again before writing')
    apply(document, config)  # Shape/target checks only; no filesystem or service readiness checks.
    encoded = (json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()
    filename = path_for(store.filename, key)
    filename.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=filename.parent, prefix='.config-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encoded)
        os.replace(temporary, filename)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return read_file(document, root, filename)


def initialize_file(database, key, document, root):
    """First install only; repeat installs never overwrite the recipient's choices."""
    filename = path_for(database, key)
    if filename.exists():
        return str(filename)
    config = read_file(document, root, filename)['config']
    filename.parent.mkdir(parents=True, exist_ok=True)
    try:
        with filename.open('x', encoding='utf-8') as out:
            json.dump(config, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.write('\n')
    except FileExistsError:
        pass
    return str(filename)
