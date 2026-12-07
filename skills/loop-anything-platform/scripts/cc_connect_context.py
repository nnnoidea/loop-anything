"""Read non-secret bridge metadata for setup; reuse captured conversation IDs."""
import json
import copy
import os
from pathlib import Path
import re
import sys


def _parse_minimal_toml(text):
    """Minimal TOML subset for cc-connect metadata (data_dir, [[projects]], [[projects.platforms]])."""
    root = {'projects': []}
    section = 'root'
    project = None
    platform = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('[[') and line.endswith(']]'):
            name = line[2:-2].strip()
            if name == 'projects':
                project = {'platforms': []}
                root['projects'].append(project)
                platform = None
                section = 'project'
            elif name == 'projects.platforms' and project is not None:
                platform = {}
                project['platforms'].append(platform)
                section = 'platform'
            else:
                section = 'other'
            continue
        if line.startswith('[') and line.endswith(']'):
            section = 'other'
            continue
        if '=' not in line:
            raise ValueError('Invalid TOML line')
        key, _, val = line.partition('=')
        key, val = key.strip(), val.strip()
        if not val:
            continue
        if val[0] == '"':
            parsed = json.loads(val.split('#')[0].strip()) if '#' not in val or val.endswith('"') else json.loads(val)
        elif val[0] == "'" and "'" in val[1:]:
            parsed = val[1:val.index("'", 1)]
        elif val.split('#', 1)[0].strip() in ('true', 'false') or val[0] in '[{+-0123456789':
            continue
        else:
            raise ValueError('Invalid TOML value')
        if section == 'root' and key == 'data_dir':
            root['data_dir'] = parsed
        elif section == 'project' and project is not None and key == 'name':
            project['name'] = parsed
        elif section == 'platform' and platform is not None and key == 'type':
            platform['type'] = parsed
    return root


def read_config(config_path):
    try:
        text = Path(config_path).expanduser().read_text(encoding='utf-8')
    except OSError:
        raise ValueError('Cannot read or parse the selected cc-connect config file') from None
    try:
        import tomllib
        return tomllib.loads(text)
    except ImportError:
        try:
            import tomli as tomllib
            return tomllib.loads(text)
        except ImportError:
            pass
    except Exception:
        raise ValueError('Cannot read or parse the selected cc-connect config file') from None
    try:
        return _parse_minimal_toml(text)
    except Exception:
        raise ValueError('Cannot read or parse the selected cc-connect config file') from None


def catalog(config_path):
    config = read_config(config_path)
    bots = []
    for project in config.get('projects', []):
        name = project.get('name', '')
        platforms = project.get('platforms', [])
        for platform in platforms:
            kind = platform.get('type', '')
            unique = sum(p.get('name') == name for p in config.get('projects', [])) == 1 and sum(p.get('type') == kind for p in platforms) == 1
            bots.append({'project': name, 'platform': kind, 'label': name + ' · ' + kind, 'selectable': bool(name and kind and unique),
                         **({} if unique else {'error': 'Multiple Bots share this project/platform; cc-connect send cannot select one reliably'})})
    directory = config.get('data_dir')
    if isinstance(directory, str):
        directory = re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', lambda m: os.environ.get(m[1], m[0]), directory)
    if directory and not isinstance(directory, str):
        raise ValueError('cc-connect data_dir must be text')
    return {'bots': bots, 'data_dir': directory or None}


def prepare_delivery(session, expected=None):
    """Use an already saved root; all other session interpretation belongs to the bridge."""
    context = copy.deepcopy(expected) if expected else None
    parts = session.split(':', 3)
    root = (context or {}).get('thread_root')
    if len(parts) == 4 and parts[0] in ('feishu', 'lark') and parts[2] == 'thread' and root and root != parts[3]:
        session = f'{parts[0]}:{parts[1]}:root:{root}'
    return {'session': session, 'conversation': context}


if __name__ == '__main__':
    try:
        if sys.argv[1:2] == ['--catalog']:
            value = catalog(sys.argv[2])
        else:
            raise ValueError('Use --catalog CONFIG to inspect the configured bridge')
        print(json.dumps(value, ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(2)
