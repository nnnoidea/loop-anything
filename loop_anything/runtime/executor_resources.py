"""Deliver declared package assets with process requests, using existing asset contracts."""
import base64
import os
from pathlib import Path
import tempfile

from loop_anything.packaging.packages import (
    collect_assets, decode_assets, file_hash, installed_asset, installed_assets, json_bytes, load_installed, member_path,
)
from loop_anything.runtime.model import Invalid


def platform_skill_bundle():
    from loop_anything.capabilities import LOADED_BUILD
    from loop_anything.paths import platform_skill_directory
    source = platform_skill_directory()
    assets = {}
    skill_md = source / 'SKILL.md'
    if skill_md.is_file():
        assets['SKILL.md'] = (skill_md.read_bytes(), False)
    scripts_dir = source / 'scripts'
    if scripts_dir.is_dir():
        for path in sorted(scripts_dir.glob('*.py')):
            if path.is_file():
                assets['scripts/' + path.name] = (path.read_bytes(), os.access(path, os.X_OK))
    refs_dir = source / 'references'
    if refs_dir.is_dir():
        for ref_name in ('run.md', 'scoped-entry.md', 'communication.md'):
            path = refs_dir / ref_name
            if path.is_file():
                assets['references/' + path.name] = (path.read_bytes(), False)
    files = [{'path': name, 'base64': base64.b64encode(data).decode(), 'executable': executable}
             for name, (data, executable) in sorted(assets.items())]
    content = {'key': 'platform-skill-' + LOADED_BUILD, 'files': files}
    return dict(content, digest=file_hash(json_bytes(content)))


def snapshot(store, metadata, *, command=(), cwd=None, asset_manifest=()):
    workdir = None
    if metadata.get('kind') in ('task', 'resume') and metadata.get('run_id'):
        from loop_anything.runtime.timelines import task_resources
        run=store.get(metadata['run_id'])
        execution=next(e for e in run['executions'] if e['id']==metadata['execution_id'])
        key,_=task_resources(run,execution['node'])
        document, root = load_installed(store.filename, key)
        assets = installed_assets(document, root)
        with store.connection() as db:
            original = db.execute('SELECT root FROM loop_packages WHERE key=?', (key,)).fetchone()[0]
        roots = list(dict.fromkeys([str(root), original]))
    elif metadata.get('kind')=='observation':
        key=metadata['loop_key']
        document,root=load_installed(store.filename,key)
        manifest = document['files']
        selected = set()
        for include in asset_manifest:
            prefix = member_path(include)
            matches = {name for name in manifest if name == prefix or name.startswith(prefix+'/')}
            if not matches:
                raise Invalid('Missing observation package resource: '+prefix)
            selected.update(matches)
        # Arguments resolving to package members (including the script itself) are dependencies.
        directory = Path(os.path.normpath(cwd)) if cwd else root
        if directory.is_relative_to(root) and directory != root and directory.is_dir():
            workdir = member_path(directory.relative_to(root).as_posix())
        for argument in command:
            candidate = Path(os.path.normpath(directory / argument))
            if candidate.is_relative_to(root):
                name = candidate.relative_to(root).as_posix()
                if name in manifest:
                    selected.add(name)
        assets = {name:installed_asset(document,root,name) for name in selected}
        roots=[str(root)]
    elif metadata.get('kind') == 'communication':
        from loop_anything.runtime.communication import service
        row = service(store).get(metadata['request_id'])
        if not row.get('resource_root'):
            return {'platform_skill': platform_skill_bundle()}
        root = Path(row['resource_root'])
        assets = collect_assets(root, row.get('context', {}).get('asset_manifest', []))
        key, roots = metadata['request_id'], [str(root)]
    else:
        return None
    files = [{'path': name, 'base64': base64.b64encode(data).decode(), 'executable': executable}
             for name, (data, executable) in sorted(assets.items())]
    content = {'key': key, 'files': files}
    bundle = dict(content, roots=roots, digest=file_hash(json_bytes(content)),
                  platform_skill=platform_skill_bundle())
    if workdir:
        bundle['workdir'] = workdir
    return bundle


def materialize(bundle, cache):
    content = {k: bundle[k] for k in ('key', 'files')}
    fingerprint = file_hash(json_bytes(content))
    if fingerprint != bundle['digest']:
        raise Invalid('Execution resource checksum mismatch')
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    root = cache / fingerprint
    if root.is_dir():
        return root
    assets = decode_assets(bundle['files'])
    # The receiver serializes this short materialization; incomplete directories never become caches.
    with tempfile.TemporaryDirectory(dir=cache) as temporary:
        staging = Path(temporary) / 'resources'
        staging.mkdir()
        for name, (data, executable) in assets.items():
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o700 if executable else 0o600)
        staging.rename(root)
    return root
