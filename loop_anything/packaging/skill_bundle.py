"""Export the platform Skill and thin business Loop launcher Skills. Author Skills stay bound to nodes in Loop packages."""
import io
import json
import re
import sys
from pathlib import Path
import zipfile
from loop_anything.runtime.model import Invalid
from loop_anything.paths import platform_skill_directory

RESERVED_SKILL_NAMES = {'loop-anything-platform'}


def _version_rank(entry):
    parts = [(0, int(token)) if token.isdigit() else (1, token)
             for token in re.split(r'(\d+)', str(entry.get('version', '')))]
    return parts, str(entry.get('key', ''))


def launcher_skill_name(loop_id):
    slug = re.sub(r'[^a-z0-9]+', '-', str(loop_id or '').lower()).strip('-')
    if not slug:
        raise Invalid('Loop ID cannot form a valid launcher Skill directory name: ' + str(loop_id))
    name = slug if slug.startswith('loop-') else 'loop-' + slug
    if name in RESERVED_SKILL_NAMES:
        name = 'loop-launcher-' + slug
    return name


def select_installed_loops(catalog, selectors=(), sync_all=False):
    if not selectors and not sync_all:
        raise Invalid('Supply --loop <id_or_key> or --sync-loops')
    active = [item for item in catalog if not item.get('archived_at')]
    chosen = {}
    if sync_all:
        grouped = {}
        for item in active:
            grouped.setdefault(item['loop_id'], []).append(item)
        for loop_id, versions in sorted(grouped.items()):
            chosen[loop_id] = max(versions, key=_version_rank)
    for target in selectors:
        exact = next((item for item in catalog if item['key'] == target), None)
        if exact is not None:
            chosen[exact['loop_id']] = exact
            continue
        matches = [item for item in active if item['loop_id'] == target]
        if not matches:
            raise Invalid('Installed Loop not found on target platform: ' + str(target))
        chosen[target] = max(matches, key=_version_rank)
    if not chosen:
        raise Invalid('No active installed Loops found on the target platform')
    seen_folders = {}
    for loop_id in sorted(chosen):
        folder = launcher_skill_name(loop_id)
        if folder in seen_folders:
            raise Invalid('Loop IDs %s and %s map to the same launcher folder %s' % (seen_folders[folder], loop_id, folder))
        seen_folders[folder] = loop_id
    return [chosen[loop_id] for loop_id in sorted(chosen)]


def _clean_line(text, limit=240):
    collapsed = ' '.join(str(text or '').split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit - 1].rstrip() + '…'


def render_loop_launcher(loop, platform_url=None):
    bp = loop['loop_definition']
    loop_id = bp['id']
    key = loop['key']
    version = bp.get('version', '1')
    display_name = (bp.get('name') or loop_id).strip()
    guide = bp.get('guide') or {}
    node_names = ', '.join((node.get('label') or nid) for nid, node in list((bp.get('nodes') or {}).items())[:6])
    raw_summary = bp.get('description') or guide.get('purpose') or (f'Workflow steps: {node_names}.' if node_names else 'Installed Loop workflow.')
    summary = _clean_line(raw_summary, 240)
    folder = launcher_skill_name(loop_id)
    description = (
        f'{display_name}: {summary} '
        'Use in user conversations to locate this Loop on Loop Anything and start or continue a Run instead of executing the multi-step workflow inline. '
        'Skip this Skill if your prompt already contains an assigned Run task dispatch (run_id / task_id).'
    )
    target_flag = f' --url {json.dumps(platform_url)}' if platform_url else ''
    results_note = _clean_line(guide.get('results', ''), 260)
    lines = [
        '---',
        f'name: {folder}',
        f'description: {json.dumps(description, ensure_ascii=False)}',
        'metadata:',
        '  provider: loop-anything-launcher',
        f'  loop_id: {json.dumps(loop_id, ensure_ascii=False)}',
        '---',
        '',
        f'# {display_name} (`{loop_id}`)',
        '',
        '> **Assigned Run tasks:** If your prompt already includes a dispatched `Run context` (`run_id`, `task_id`, or `tool_url`), close this launcher immediately and execute your assigned task directly from that dispatch.',
        '',
        f'- **Business summary:** {summary}',
    ]
    if results_note:
        lines.append(f'- **Deliverables & progress:** {results_note}')
    lines.extend([
        f'- **Installed Loop:** `loop_id` `{loop_id}` · exported `key` `{key}` (version `{version}`)',
        f'- **Client entry:** `python3 ../loop-anything-platform/scripts/call.py TOOL --arguments JSON{target_flag}` (or `loop-anything tool TOOL --arguments JSON{target_flag}`)',
        '',
        '## Locate and start or continue a Run',
        '',
        f'1. **Review prior work & history:** Call `list_timelines` with `view="search"` (by topic/benchmark `query` or `tag`, or `{json.dumps({"view": "search", "loop_id": loop_id}, ensure_ascii=False)}`) — and `compare_timelines` when related explorations exist — to check prior top metrics, decisions, and approaches that already succeeded or failed. Ask whether to continue an existing Timeline or start a new one when prior work matches.',
        f'2. **Confirm goal, constraints, and tags:** Call `read_loop` with `{json.dumps({"key": key}, ensure_ascii=False)}` if you need startup `input_schema` or the Loop handbook. Align `objective`, `constraints` (such as budget/benchmark), and 1–2 concise `tags` so related attempts group automatically on the comparison board.',
        '3. **Launch on the platform:** Call `start_run` with a stable `request_id`, `key`, `title`, and either `timeline_id` or `objective` / `constraints` / `tags`. If `start_run` returns `next` (no automatic entry task), read the Loop `handbook` (via `resolved_path` or `read_loop` `asset_path`), call `acquire_run`, schedule the initial business tasks per the handbook, and call `finish`. Reply to the user with the returned `web_url` (and `compare_url` when present) plus a brief summary rather than running long stages inline.',
        '',
    ])
    return '\n'.join(lines)


def bundle_loop_launchers(loops, platform_url=None):
    if not loops:
        raise Invalid('At least one installed Loop is required to build launcher Skills')
    files = {}
    entries = []
    for loop in loops:
        bp = loop['loop_definition']
        folder = launcher_skill_name(bp['id'])
        rel = f'launchers/{folder}/SKILL.md'
        files[rel] = render_loop_launcher(loop, platform_url=platform_url).encode('utf-8')
        entries.append((bp.get('name') or bp['id'], bp['id'], loop['key'], rel))
    listing = '\n'.join(f'- [{name} (`{lid}`)]({rel}) — `{key}`' for name, lid, key, rel in entries)
    source_note = f' exported from `{platform_url}`' if platform_url else ''
    files['README.md'] = (
        f'# Loop Anything · Loop Launcher Skills\n\n'
        f'Thin user-conversation launchers{source_note}. Install alongside `loop-anything-platform` so everyday domain prompts locate the Loop and start or continue a Run.\n\n'
        f'{listing}\n'
    ).encode('utf-8')
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(name, content)
    return raw.getvalue()


def fetch_loops_for_launchers(selectors=(), sync_all=False, store=None, url=None, space=None, wait=30):
    include_archived = bool(selectors and not sync_all)
    if store is not None:
        from loop_anything.interfaces.platform_tools import PlatformTools
        tools = PlatformTools(store)
        catalog = tools.call('list_loops', {'include_archived': include_archived})['loops']
        selected = select_installed_loops(catalog, selectors=selectors, sync_all=sync_all)
        return [tools.call('read_loop', {'key': item['key']})['loop'] for item in selected], None
    from loop_anything.runtime.tool_client import module
    target_url = module('spaces').resolve(url, space)
    call_mod = module('call')

    def invoke(tool_name, arguments):
        payload = json.dumps({'tool': tool_name, 'arguments': arguments}, ensure_ascii=False).encode('utf-8')
        reply = call_mod.fetch(target_url + '/api/tools', data=payload, wait=wait)
        if not isinstance(reply, dict) or not reply.get('ok'):
            detail = reply.get('error') if isinstance(reply, dict) else reply
            if isinstance(detail, dict):
                detail = detail.get('message') or json.dumps(detail, ensure_ascii=False)
            raise Invalid(f'{tool_name} failed at {target_url}: {detail}')
        return reply

    catalog = invoke('list_loops', {'include_archived': include_archived})['loops']
    selected = select_installed_loops(catalog, selectors=selectors, sync_all=sync_all)
    loaded = [invoke('read_loop', {'key': item['key']})['loop'] for item in selected]
    return loaded, target_url


def install_skills(data, directory, replace=False):
    """Install only our generated archive; do not accept third-party ZIP paths."""
    root = Path(directory).expanduser().resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {Path(*Path(name).parts[1:]): archive.read(name) for name in archive.namelist()
                 if Path(name).parts[0] in ('platform', 'launchers') and len(Path(name).parts) > 1}
    if not files:
        raise Invalid('Archive contains no installable Loop Anything Skills')
    folders = sorted({path.parts[0] for path in files})
    for relative, content in files.items():
        target = root / relative
        if any(p.exists() and not p.is_dir() for p in target.parents):
            raise Invalid('Skill destination parent is not a directory: ' + str(target))
        if target.exists() and (not target.is_file() or (target.read_bytes() != content and not replace)):
            raise Invalid('Skill already differs at %s; choose another directory or use --replace to update generated files' % target)
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    client = root / 'loop-anything-platform/scripts/call.py'
    if not client.is_file():
        client = platform_skill_directory() / 'scripts/call.py'
    return {'directory': str(root), 'skills': folders,
            'check': [sys.executable, str(client), 'check']}


def bundle(url=None, installation_url=None):
    from loop_anything.capabilities import VERSION, LOADED_BUILD
    source = platform_skill_directory()
    files = {}
    name = 'loop-anything-platform'
    prefix = 'platform/' + name + '/'
    for path in source.rglob('*'):
        if not path.is_file() or path.suffix not in ('.md', '.py', '.json', '.mjs', '.txt'):
            continue
        files[prefix + path.relative_to(source).as_posix()] = path.read_bytes()
    from loop_anything.authoring_guidance import render_guide
    files[prefix + 'references/platform-capabilities.md'] = render_guide().encode('utf-8')
    files[prefix + '.platform-build.json'] = json.dumps({'version': VERSION, 'build': LOADED_BUILD}, ensure_ascii=False, indent=2).encode('utf-8')
    if url:
        files[prefix + 'platform-source.json'] = json.dumps({'platform_url':url},ensure_ascii=False,indent=2).encode('utf-8')
    entry = ('# Loop Anything · Platform Skill\n\n'
             '**English** | [简体中文](README.zh-CN.md)\n\n'
             '[Operate and build Loops](platform/loop-anything-platform/SKILL.md). '
             'The same package includes references for [external workflow push & migration](platform/loop-anything-platform/references/external-push.md) '
             'and [headless client receivers](platform/loop-anything-platform/references/local-scheduling.md). '
             'Export thin business launcher Skills with `loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-directory> --replace` '
             'so everyday prompts locate installed Loops directly. '
             'During a Run each role receives its business instructions in its assignment.\n\n')
    entry_zh = ('# Loop Anything · 平台 Skill\n\n'
                '[English](README.md) | **简体中文**\n\n'
                '[运行与构建 Loop](platform/loop-anything-platform/SKILL.md)。'
                '同一包内附[外部工作流主动上报与迁移](platform/loop-anything-platform/references/external-push.md)与'
                '[无头接单执行端](platform/loop-anything-platform/references/local-scheduling.md)参考。'
                '可通过 `loop-anything skills --loop <loop_id> --install-dir <Agent-Skill-目录> --replace` 为已安装业务 Loop 导出极薄启动器 Skill。'
                '运行时，平台随任务下发各节点的业务指令。\n\n')
    if installation_url:
        entry += '[Download the platform installer](' + installation_url + '). Follow the README.md in the extracted package.\n'
        entry_zh += '[下载平台安装包](' + installation_url + ')。首次安装步骤见解压后的 README.zh-CN.md。\n'
    else:
        entry += 'For first-time installation, start with README.md in the source repository.\n'
        entry_zh += '首次安装平台请阅读源码仓库的 README.zh-CN.md。\n'
    provenance_en = (' This bundle was exported by ' + url + '.\n') if url else '\n'
    provenance_zh = ('本包导出来源：' + url + '。\n') if url else '\n'
    entry += ('\n**Installation:** install Loop Anything with `python3 install.py` for a local workspace, task tools, and team connections. New profiles select automatically from recorded addresses, preferring team when both exist. '
              'Installation has one path; do not ask for a role or deployment mode. Configure a team with `loop-anything spaces --team-url URL`; '
              'override the preference with `--default local|team` or restore `--default auto`. Installing Skills never changes that personal choice or uploads local work. '
              'Receiving and schedules require an explicit start.' + provenance_en)
    entry_zh += ('\n**给安装 Agent：** 运行 `python3 install.py` 安装 Loop Anything，一次具备本地工作台、任务工具和团队连接能力，未指定偏好时按已记录地址自动选择，两个都有时优先团队；无需再询问安装角色。'
                 '团队地址由 `loop-anything spaces --team-url URL` 配置，`--default local|team` 指定默认，`--default auto` 恢复自动选择。'
                 '更新 Skill 不修改个人空间选择，不上传本地工作；接单和定时任务须明确启动。' + provenance_zh)
    files['README.md'] = entry.encode('utf-8')
    files['README.zh-CN.md'] = entry_zh.encode('utf-8')
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(name, content)
    return raw.getvalue()


def build_wheel():
    """Dynamically build a PEP 427 wheel from the running server's package and platform Skill."""
    import base64
    import csv
    import hashlib
    import loop_anything
    from loop_anything.capabilities import VERSION, LOADED_BUILD
    from loop_anything.authoring_guidance import render_guide

    dist_name = 'loop_anything'
    version = VERSION
    filename = f'{dist_name}-{version}-py3-none-any.whl'
    dist_info = f'{dist_name}-{version}.dist-info'
    data_skill_prefix = f'{dist_name}-{version}.data/data/share/loop-anything/skills/loop-anything-platform/'

    pkg_root = Path(loop_anything.__file__).resolve().parent
    skill_root = platform_skill_directory()
    files = {}

    pkg_exts = {'.py', '.html', '.js', '.css', '.txt', '.json', '.md'}
    for path in sorted(pkg_root.rglob('*')):
        if not path.is_file() or '__pycache__' in path.parts or path.name == '.DS_Store':
            continue
        if path.suffix not in pkg_exts:
            continue
        rel = path.relative_to(pkg_root).as_posix()
        files['loop_anything/' + rel] = path.read_bytes()

    skill_exts = {'.md', '.py', '.json', '.mjs', '.txt'}
    for path in sorted(skill_root.rglob('*')):
        if not path.is_file() or '__pycache__' in path.parts or path.name == '.DS_Store':
            continue
        if path.suffix not in skill_exts:
            continue
        rel = path.relative_to(skill_root).as_posix()
        files[data_skill_prefix + rel] = path.read_bytes()
    files[data_skill_prefix + 'references/platform-capabilities.md'] = render_guide().encode('utf-8')
    files[data_skill_prefix + '.platform-build.json'] = json.dumps(
        {'version': version, 'build': LOADED_BUILD}, ensure_ascii=False, indent=2
    ).encode('utf-8')

    files[f'{dist_info}/METADATA'] = (
        'Metadata-Version: 2.1\n'
        'Name: loop-anything\n'
        f'Version: {version}\n'
        'Summary: Your agent builds it. The engine keeps it running.\n'
        'Requires-Python: >=3.9\n\n'
    ).encode('utf-8')
    files[f'{dist_info}/WHEEL'] = (
        'Wheel-Version: 1.0\n'
        'Generator: loop-anything\n'
        'Root-Is-Purelib: true\n'
        'Tag: py3-none-any\n\n'
    ).encode('utf-8')
    files[f'{dist_info}/entry_points.txt'] = (
        '[console_scripts]\n'
        'loop-anything = loop_anything.__main__:main\n'
    ).encode('utf-8')

    record_buf = io.StringIO()
    writer = csv.writer(record_buf, lineterminator='\n')
    ordered_names = sorted(files)
    for arcname in ordered_names:
        content = files[arcname]
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b'=').decode('ascii')
        writer.writerow([arcname, f'sha256={digest}', str(len(content))])
    record_name = f'{dist_info}/RECORD'
    writer.writerow([record_name, '', ''])
    files[record_name] = record_buf.getvalue().encode('utf-8')

    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as archive:
        for arcname in [*ordered_names, record_name]:
            archive.writestr(arcname, files[arcname])
    return filename, raw.getvalue()
