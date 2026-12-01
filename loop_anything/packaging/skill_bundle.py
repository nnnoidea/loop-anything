"""Export the platform Skill. Author Skills stay bound to nodes in Loop packages."""
import io
import json
import sys
from uuid import uuid4
from pathlib import Path
import zipfile
from loop_anything.runtime.model import Invalid
from loop_anything.paths import platform_skill_directory


def install_skills(data, directory, replace=False):
    """Install only our generated archive; do not accept third-party ZIP paths."""
    root = Path(directory).expanduser().resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {Path(*Path(name).parts[1:]): archive.read(name) for name in archive.namelist()
                 if Path(name).parts[0] == 'platform'}
    folders = sorted({path.parts[0] for path in files})
    # Check the complete write set before creating anything; never follow links.
    for relative, content in files.items():
        target = root / relative
        if any(p.is_symlink() for p in (target, *target.parents) if p != root):
            raise Invalid('Skill destination contains a symbolic link: ' + str(target))
        if any(p.exists() and not p.is_dir() for p in target.parents):
            raise Invalid('Skill destination parent is not a directory: ' + str(target))
        if target.exists() and (not target.is_file() or (target.read_bytes() != content and not replace)):
            raise Invalid('Skill already differs at %s; choose another directory or use --replace to update generated files' % target)
    retired = []
    for old_name in ('loop-anything-local', 'loop-anything-dispatch'):
        entry = root / old_name / 'SKILL.md'
        if entry.parent.is_symlink() or entry.is_symlink():
            raise Invalid('Skill destination contains a symbolic link: ' + str(entry))
        if entry.exists():
            if not replace or not entry.is_file():
                raise Invalid('Previous Skill entry at %s; use --replace to retire it' % entry)
            retired.append(entry)
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    for entry in retired:
        # Keep the user's original text outside Skill discovery.
        entry.rename(entry.with_name('SKILL.' + uuid4().hex + '.retired'))
    return {'directory': str(root), 'skills': folders,
            'check': [sys.executable, str(root / 'loop-anything-platform/scripts/call.py'), 'check']}


def bundle(url, installation_url=None):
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
    files[prefix + 'platform-source.json'] = json.dumps({'platform_url':url},ensure_ascii=False,indent=2).encode('utf-8')
    entry = ('# Loop Anything · Platform Skill\n\n'
             '**English** | [简体中文](README.zh-CN.md)\n\n'
             '[Build and validate a Loop](platform/loop-anything-platform/SKILL.md). '
             'The same package includes references for [named-agent dispatch](platform/loop-anything-platform/references/dispatch.md) '
             'and [local scheduling](platform/loop-anything-platform/references/local-scheduling.md). '
             'During a Run each role receives its business instructions in its assignment.\n\n')
    entry_zh = ('# Loop Anything · 平台 Skill\n\n'
                '[English](README.md) | **简体中文**\n\n'
                '[构建与验证 Loop](platform/loop-anything-platform/SKILL.md)。'
                '同一包内附[具名 Agent 派单](platform/loop-anything-platform/references/dispatch.md)与'
                '[本机调度](platform/loop-anything-platform/references/local-scheduling.md)参考。'
                '运行时，平台随任务下发各节点的业务指令。\n\n')
    if installation_url:
        entry += '[Download the platform installer](' + installation_url + '). Follow the README.md in the extracted package.\n'
        entry_zh += '[下载平台安装包](' + installation_url + ')。首次安装步骤见解压后的 README.zh-CN.md。\n'
    else:
        entry += 'For first-time installation, start with README.md in the source repository.\n'
        entry_zh += '首次安装平台请阅读源码仓库的 README.zh-CN.md。\n'
    entry += ('\n**Installation:** install Loop Anything with `python3 install.py` for a local workspace, task tools, and team connections. New profiles select automatically from recorded addresses, preferring team when both exist. '
              'Installation has one path; do not ask for a role or deployment mode. Configure a team with `loop-anything spaces --team-url URL`; '
              'override the preference with `--default local|team` or restore `--default auto`. Installing Skills never changes that personal choice or uploads local work. '
              'Receiving and schedules require an explicit start. This bundle was exported by '+url+'.\n')
    entry_zh += ('\n**给安装 Agent：** 运行 `python3 install.py` 安装 Loop Anything，一次具备本地工作台、任务工具和团队连接能力，未指定偏好时按已记录地址自动选择，两个都有时优先团队；无需再询问安装角色。'
                 '团队地址由 `loop-anything spaces --team-url URL` 配置，`--default local|team` 指定默认，`--default auto` 恢复自动选择。'
                 '更新 Skill 不修改个人空间选择，不上传本地工作；接单和定时任务须明确启动。本包导出来源：'+url+'。\n')
    files['README.md'] = entry.encode('utf-8')
    files['README.zh-CN.md'] = entry_zh.encode('utf-8')
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(name, content)
    return raw.getvalue()
