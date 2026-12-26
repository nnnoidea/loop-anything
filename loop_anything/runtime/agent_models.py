"""Loop model preferences for Agent commands launched by the platform."""
import os
from pathlib import PureWindowsPath
import re
import sys

from loop_anything.runtime.implementations import options
from loop_anything.runtime.model import Invalid


DEFAULT_MODEL_ENV = 'LOOP_ANYTHING_DEFAULT_MODEL'
MODEL_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}')
MODEL_FLAG = re.compile(r'-(?:[A-Za-z0-9]|-[A-Za-z0-9][A-Za-z0-9_-]{0,63})')
_UNSET = object()

CLI_ADAPTERS = {
    'codex': {
        'executables': ('codex',),
        'model_flag': '--model',
        'aliases': ('--model', '-m'),
        'placement': 'codex',
    },
    'claude': {
        'executables': ('claude',),
        'model_flag': '--model',
        'aliases': ('--model',),
        'placement': 'leading',
    },
    'gemini': {
        'executables': ('gemini',),
        'model_flag': '--model',
        'aliases': ('--model', '-m'),
        'placement': 'leading',
    },
}


def default_model():
    """Return the configured fallback model from LOOP_ANYTHING_DEFAULT_MODEL, or None."""
    value = os.environ.get(DEFAULT_MODEL_ENV, '').strip()
    if not value or not MODEL_NAME.fullmatch(value):
        return None
    return value


def __getattr__(name):
    if name == 'DEFAULT_MODEL':
        return default_model()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def __dir__():
    return sorted(set(globals()) | {'DEFAULT_MODEL'})


def _current_default_model():
    return getattr(sys.modules[__name__], 'DEFAULT_MODEL')


def validate_model_flag(flag):
    if not isinstance(flag, str) or not MODEL_FLAG.fullmatch(flag):
        raise Invalid('model_flag must be a CLI option such as --model or -m')
    return flag


def _executable_name(command):
    if not command or not isinstance(command, (list, tuple)) or not isinstance(command[0], str):
        return ''
    return PureWindowsPath(command[0]).name.lower().removesuffix('.exe')


def codex_command(command):
    return _executable_name(command) == 'codex'


def resolve_adapter(command, *, agent_cli=None, model_flag=None):
    """Resolve the model-flag adapter for a built-in CLI or custom model_flag."""
    exe = _executable_name(command)
    if not exe:
        return None
    builtin = next((name for name, spec in CLI_ADAPTERS.items() if exe in spec['executables']), None)
    if model_flag not in (None, ''):
        flag = validate_model_flag(model_flag)
        if builtin and agent_cli in (None, builtin):
            spec = CLI_ADAPTERS[builtin]
            aliases = tuple(dict.fromkeys((flag, *spec['aliases'])))
            return {
                'name': builtin,
                'model_flag': flag,
                'aliases': aliases,
                'placement': spec['placement'],
                'custom_flag': flag != spec['model_flag'],
            }
        return {
            'name': agent_cli or 'custom',
            'model_flag': flag,
            'aliases': (flag,),
            'placement': 'custom',
            'custom_flag': True,
        }
    if builtin and agent_cli in (None, builtin):
        spec = CLI_ADAPTERS[builtin]
        return {
            'name': builtin,
            'model_flag': spec['model_flag'],
            'aliases': spec['aliases'],
            'placement': spec['placement'],
            'custom_flag': False,
        }
    return None


def adapter_for(config):
    if not isinstance(config, dict):
        return None
    command = config.get('command')
    if not command:
        return None
    return resolve_adapter(command, agent_cli=config.get('agent_cli'), model_flag=config.get('model_flag'))


def mode(config):
    if config.get('dispatch'):
        return 'delegated'
    command = config.get('command')
    if not command:
        return 'manual'
    try:
        if adapter_for(config) is not None:
            return 'managed'
    except Invalid:
        return 'executor'
    return 'executor'


def targets(document):
    from loop_anything.runtime.flow_agent import NODE
    definition = document['loop_definition']
    candidates = document.get('implementations', {})
    for ident, node in definition['nodes'].items():
        agents = {key: config for key, config in options(candidates.get(ident)).items()
                  if config.get('kind') == 'agent'}
        if agents:
            yield ident, node.get('label') or ident, agents
    if definition.get('flow_agent'):
        yield NODE, '流程决策', {'default': definition['flow_agent']}


def validate(document, settings):
    if not isinstance(settings, dict) or set(settings) - {'default', 'nodes'}:
        raise Invalid('agent_models 只接受 default 和 nodes')
    overrides = settings.get('nodes', {})
    if not isinstance(overrides, dict):
        raise Invalid('agent_models.nodes 必须按节点 ID 配置')
    allowed = {ident for ident, _, _ in targets(document)}
    if set(overrides) - allowed:
        raise Invalid('只能为有 Agent 实现的节点配置模型')
    candidates = ([settings['default']] if 'default' in settings and settings['default'] is not None else []) + [
        model for model in overrides.values() if model is not None
    ]
    for model in candidates:
        if not isinstance(model, str) or not MODEL_NAME.fullmatch(model):
            raise Invalid('模型名须以字母或数字开头，不含空白字符')


def _parse_model_arguments(command, aliases=('--model', '-m')):
    args = [command[0]]
    boundary = command.index('--') if '--' in command else len(command)
    all_flags = set(aliases)
    long_flags = tuple(f for f in aliases if f.startswith('--'))
    short_flags = tuple(f for f in aliases if len(f) == 2 and f.startswith('-') and not f.startswith('--'))
    source = iter(command[1:boundary])
    model = None
    first_position = None
    for operand in source:
        if operand in all_flags:
            if first_position is None:
                first_position = len(args)
            model = next(source, None)
            continue
        matched = False
        for flag in long_flags:
            prefix = flag + '='
            if operand.startswith(prefix):
                if first_position is None:
                    first_position = len(args)
                model = operand[len(prefix):]
                matched = True
                break
        if matched:
            continue
        for flag in short_flags:
            if operand.startswith(flag) and not operand.startswith('--') and len(operand) > 2:
                if first_position is None:
                    first_position = len(args)
                model = operand[2:].lstrip('=')
                matched = True
                break
        if matched:
            continue
        args.append(operand)
    return model, args, command[boundary:], first_position


def model_arguments(command, aliases=('--model', '-m')):
    """Separate configured model flags from the rest of argv, up to --."""
    model, args, tail, _ = _parse_model_arguments(command, aliases)
    return model, args, tail


def effective_model(config, ident, settings, fallback=None):
    settings = settings or {}
    adapter = adapter_for(config)
    aliases = adapter['aliases'] if adapter else ('--model', '-m')
    command = config.get('command') if isinstance(config, dict) else None
    declared = model_arguments(command, aliases)[0] if command else None
    return (settings.get('nodes', {}).get(ident) or settings.get('default')
            or declared or fallback or None)


def describe(document, settings, fallback=_UNSET):
    settings = settings or {}
    if fallback is _UNSET:
        fallback = _current_default_model()
    return {'default': settings.get('default'), 'fallback': fallback, 'nodes': {
        ident: {'label': label, 'override': settings.get('nodes', {}).get(ident),
                'candidates': {key: mode(config) for key, config in agents.items()},
                'models': {key: effective_model(config, ident, settings, fallback) for key, config in agents.items()
                           if mode(config) == 'managed'}}
        for ident, label, agents in targets(document)
    }}


def annotate(document, settings, fallback=None):
    settings = settings or {}
    for ident, _, agents in targets(document):
        for config in agents.values():
            if mode(config) != 'managed':
                continue
            adapter = adapter_for(config)
            chosen = effective_model(config, ident, settings, fallback)
            if chosen:
                config['agent_model'] = chosen
                if adapter and (adapter['placement'] == 'custom' or adapter['custom_flag']):
                    config['command'] = launch_command(config['command'], chosen, config=config)
            else:
                config.pop('agent_model', None)


def _insert_position(adapter, args, first_position):
    placement = adapter['placement']
    if placement == 'codex':
        position = 1
        for index, operand in enumerate(args[1:], 1):
            if operand in ('exec', 'e', 'resume'):
                position = index + 1
                if operand in ('exec', 'e') and 'resume' in args[position:] and '{{session_id}}' in args:
                    position = args.index('resume', position) + 1
                break
        return position
    if placement == 'leading':
        return 1
    if first_position is not None:
        return first_position
    if len(args) > 1 and (args[-1] == '-' or '{{prompt}}' in args[-1] or '{{prompt_file}}' in args[-1]):
        return len(args) - 1
    return len(args)


def launch_command(command, model, *, agent_cli=None, model_flag=None, config=None):
    """Inject or replace the CLI model flag while keeping arguments after -- verbatim."""
    if not model or not command:
        return command
    if config is not None:
        adapter = resolve_adapter(
            command,
            agent_cli=agent_cli if agent_cli is not None else config.get('agent_cli'),
            model_flag=model_flag if model_flag is not None else config.get('model_flag'),
        )
    else:
        adapter = resolve_adapter(command, agent_cli=agent_cli, model_flag=model_flag)
    if adapter is None:
        return command
    declared, args, tail, first_position = _parse_model_arguments(command, adapter['aliases'])
    if declared == model:
        return command
    position = _insert_position(adapter, args, first_position)
    return args[:position] + [adapter['model_flag'], model] + args[position:] + tail
