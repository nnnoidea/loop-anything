from tests.runtime_fixture import seeded_draft
"""Recipient configuration affects execution, never the shared package or previous Runs."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.configuration import TEMPLATE, read, write, apply
from loop_anything.packaging.packages import make_archive, read_archive, install, load_installed, installed_assets, smoke
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.model import Invalid, Conflict
from loop_anything.runtime.store import Store
from test_packages import document, assets


class LoopConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity')})
        env.start(); self.addCleanup(env.stop)
        self.store = Store(self.root / 'one' / 'runs.db')
        self.doc = document()
        self.doc['loop_definition']['defaults'] = {'service_url': 'author.example', 'dataset': 'author/data', 'untouched': 4}
        self.raw = make_archive(self.doc, assets())
        self.key = install(self.store, self.raw)['key']

    def save(self, value):
        return write(self.store, self.key, value, read(self.store, self.key)['revision'])

    def test_shared_template_and_recipient_file_are_separate_and_immutable_runs_keep_snapshot(self):
        packaged, files, _, _ = read_archive(self.raw)
        self.assertIn(TEMPLATE, files)
        original = copy.deepcopy(self.doc)
        saved = read(self.store, self.key)
        self.assertTrue(saved['exists'])
        self.assertNotIn('packages', Path(saved['path']).parts[-2:])
        config = {'inputs': {'dataset': '/receiver/dataset', 'service_url': 'https://receiver.example'},
                  'implementations': {'initialize': {'default': {'cwd': str(self.root), 'command': [sys.executable, '-c', 'print("configured")']}}}}
        self.save(config)
        run = self.store.create(self.key, 'configured', inputs={'dataset': '/one-run/override'})
        self.assertEqual(run['inputs'], {'dataset': '/one-run/override', 'service_url': 'https://receiver.example', 'untouched': 4})
        self.assertEqual(run['implementations']['initialize']['options']['default']['cwd'], str(self.root))
        self.assertEqual(run['configuration']['config'], config)
        self.assertEqual(self.doc, original)
        self.save({'inputs': {'dataset': '/next'}})
        self.assertEqual(self.store.get(run['id'])['configuration']['config'], config)
        self.assertEqual(Store(self.store.filename).create(self.key, 'next')['inputs']['dataset'], '/next')
        doc, root = load_installed(self.store.filename, self.key)
        exported = make_archive(doc, installed_assets(doc, root))
        self.assertEqual(exported, self.raw)
        second = Store(self.root / 'two' / 'runs.db')
        install(second, exported)
        self.assertEqual(second.create(self.key, 'other')['inputs']['dataset'], 'author/data')
        install(self.store, self.raw)
        self.assertEqual(read(self.store, self.key)['config'], {'inputs': {'dataset': '/next'}})

    def test_agent_models_follow_node_then_loop_default_and_pin_existing_runs(self):
        doc = document()
        doc['implementations']['initialize']['options']['default'] = {
            'kind': 'agent', 'command': ['codex', '-a', 'never', 'exec', '--model=gpt-6.2-sol', '-'],
        }
        doc['implementations']['initialize']['options']['plain'] = {'kind':'agent','command':['codex','exec','-']}
        doc['implementations']['finish']['options']['default'] = {'kind': 'agent'}
        raw = make_archive(doc, assets())
        key = install(self.store, raw)['key']
        write(self.store, key, {'inputs': {'dataset': '/data'}}, read(self.store, key)['revision'])
        tools = PlatformTools(self.store)
        baseline = tools.call('loop_config', {'action': 'read_models', 'key': key})
        self.assertIsNone(baseline['default'])
        self.assertEqual(baseline['fallback'], 'gpt-6.1-sol')
        self.assertEqual(baseline['nodes']['initialize']['models']['default'], 'gpt-6.2-sol')
        self.assertEqual(baseline['nodes']['initialize']['models']['plain'], 'gpt-6.1-sol')
        self.assertEqual(baseline['nodes']['finish']['candidates'], {'default': 'manual'})
        first = self.store.create(key, 'default')
        saved = tools.call('loop_config', {'action': 'set_models', 'key': key, 'revision': baseline['revision'],
                          'models': {'default': 'gpt-6.2-sol', 'nodes': {'initialize': 'gpt-6.1-terra'}}})
        self.assertEqual(saved['nodes']['initialize']['override'], 'gpt-6.1-terra')
        self.assertEqual(read(self.store, key)['config']['inputs'], {'dataset': '/data'})
        self.assertEqual(self.store.get(first['id'])['implementations']['initialize']['options']['default']['agent_model'],
                         'gpt-6.2-sol')
        second = self.store.create(key, 'overridden')
        engine = Engine(self.store)
        try:
            initial = first['implementations']['initialize']['options']
            self.assertIn('--model=gpt-6.2-sol', engine.implementation(initial['default'])['command'])
            self.assertEqual(engine.implementation(initial['plain'])['command'], ['codex','exec','--model','gpt-6.1-sol','-'])
            actual = engine.implementation(second['implementations']['initialize']['options']['default'])
            self.assertEqual(actual['command'], ['codex', '-a', 'never', 'exec', '--model', 'gpt-6.1-terra', '-'])
        finally:
            engine.close()
        self.assertNotIn('agent_model', second['implementations']['finish']['options']['default'])
        with self.assertRaises(Invalid):
            tools.call('loop_config', {'action': 'set_models', 'key': key, 'revision': saved['revision'],
                       'models': {'default': '--config some.invalid.value'}})
        tools.call('loop_config', {'action': 'set_models', 'key': key, 'revision': saved['revision'], 'models': {'default': 'gpt-6.1-terra'}})
        third = self.store.create(key, 'inherit')
        self.assertEqual(third['implementations']['initialize']['options']['default']['agent_model'], 'gpt-6.1-terra')

    def test_agent_model_flag_keeps_resume_target_and_arguments_after_separator(self):
        from loop_anything.runtime.agent_models import launch_command
        argv = ['codex', 'exec', '-c', 'other=true', 'resume',
                '{{session_id}}', '-m', 'old', '--', '--model', 'literal prompt']
        self.assertEqual(launch_command(argv, 'gpt-6.1-sol'), [
            'codex', 'exec', '-c', 'other=true', 'resume', '--model', 'gpt-6.1-sol',
            '{{session_id}}', '--', '--model', 'literal prompt',
        ])

    def test_local_candidates_fill_unbound_nodes_without_rewriting_definition_or_selecting_implicitly(self):
        doc = document(); doc['implementations'] = {}
        key = install(self.store, make_archive(doc))['key']
        config = {'implementations': {'initialize': {'codex_here': {'kind': 'agent', 'command': ['codex', 'exec', '-'], 'cwd': '/not-mounted-yet'}}},
                  'bindings': {'initialize': 'codex_here'}}
        info = read(self.store, key)
        write(self.store, key, config, info['revision'])
        run = self.store.create(key, 'new')
        self.assertEqual(run['settings']['bindings']['initialize'], 'codex_here')
        self.assertEqual(run['implementations']['initialize']['options']['codex_here']['kind'], 'agent')
        self.assertNotIn('default', run['implementations']['initialize'])
        self.assertEqual(load_installed(self.store.filename, key)[0]['implementations'], {})
        self.assertEqual(self.store.create(key, 'explicit bindings', bindings={})['settings']['bindings'], {})

    def test_existing_candidate_can_clear_execution_location_but_not_change_workflow_rules(self):
        doc = document(); doc['implementations']['initialize'] = {'options': {'default': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'remote'}}}, 'default': 'default'}
        configured = apply(doc, {'implementations': {'initialize': {'default': {'clear': ['dispatch'], 'command': ['codex', 'exec', '-']}}}})
        self.assertNotIn('dispatch', configured['implementations']['initialize'])
        self.assertIn('dispatch', doc['implementations']['initialize']['options']['default'])
        for config in ({'nodes': {}}, {'implementations': {'missing': {}}}, {'bindings': {'finish': 'unknown'}},
                       {'implementations': {'initialize': {'default': {'lifecycle': {}}}}},
                       {'implementations': {'initialize': {'default': {'kind': 'command'}}}}):
            with self.assertRaises(Invalid): apply(doc, config)
        self.save({'inputs': {'dataset': 'changed'}})
        write(self.store, self.key, {})

    def test_direct_start_and_read_only_smoke_use_the_same_execution_configuration(self):
        config = {'inputs': {'service_url': 'receiver'}, 'implementations': {'initialize': {'default': {'command': [sys.executable, '-c', 'print(1)'], 'cwd': str(self.root)}}}}
        self.save(config)
        started = self.store.create(self.key, 'configured start')
        self.assertEqual(started['inputs']['service_url'], 'receiver')
        self.assertEqual(started['implementations']['initialize']['options']['default']['cwd'], str(self.root))
        doc, root = load_installed(self.store.filename, self.key)
        report = smoke(doc, root, configuration=config)
        self.assertTrue(next(c for c in report['checks'] if c['kind'] == 'manifest')['status'] == 'pass')
        self.assertTrue(any(c['kind'] == 'cwd' and c['target'] == str(self.root) for c in report['checks']))
        tools = PlatformTools(self.store)
        names = {d['name'] for d in tools.definitions()}
        self.assertIn('loop_config', names)
        draft = seeded_draft(tools,{'name': 'Config template'})
        result = tools.call('loop_config', {'action': 'read_config', 'draft_id': draft['draft_id']})
        self.assertEqual(result['path'], TEMPLATE)
        self.assertFalse(result['exists'])
        self.assertEqual(result['config']['implementations'], {})

    def test_custom_template_and_old_archive_without_a_template_remain_usable(self):
        custom = dict(assets(), **{TEMPLATE: (json.dumps({'inputs': {'service_url': 'template.example'}}).encode(), False)})
        key = install(self.store, make_archive(self.doc, custom))['key']
        self.assertEqual(self.store.create(key, 'from template')['inputs']['service_url'], 'template.example')
        # A genuine old package has neither a configuration asset nor a recipient file.
        import io, zipfile
        doc, original, _, _ = read_archive(self.raw)
        doc['files'].pop(TEMPLATE); original.pop(TEMPLATE)
        from loop_anything.packaging.packages import json_bytes
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w') as archive:
            archive.writestr('loop.json', json_bytes(doc))
            for name, (raw, _) in original.items(): archive.writestr(name, raw)
        old = install(self.store, out.getvalue())
        Path(old['config_path']).unlink()
        self.assertEqual(self.store.create(old['key'], 'legacy')['inputs']['service_url'], 'author.example')

    def test_configured_script_actually_receives_mapped_inputs_and_json_errors_can_be_repaired(self):
        doc = document()
        doc['loop_definition']['defaults'] = {'service_url': 'original'}
        doc['loop_definition']['nodes']['initialize']['inputs'] = {'service': {'type': 'string'}}
        doc['loop_definition']['seed']['inputs'] = {'service': {'run': 'service_url'}}
        key = install(self.store, make_archive(doc, assets()))['key']
        saved = read(self.store, key)
        Path(saved['path']).write_text('{broken JSON')
        damaged = read(self.store, key)
        self.assertIn('error', damaged)
        command = [sys.executable, '-c', 'import sys,json; x=json.load(sys.stdin); print(json.dumps({\'event\':\'completed\',\'envelope\':{"settings":{"objective":"config input"},"outputs":{"result":x["inputs"]["service"]}}}))']
        config = {'inputs': {'service_url': 'receiver'}, 'implementations': {'initialize': {'default': {'command': command}}}}
        write(self.store, key, config, damaged['revision'])
        run = self.store.create(key, 'real script')
        write(self.store, key, {'inputs': {'service_url': 'next'}}, read(self.store, key)['revision'])
        engine = Engine(self.store); self.addCleanup(engine.close)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            engine.tick(run['id'])
            loaded = self.store.get(run['id'])
            if loaded['tasks']['first']['status'] in ('completed', 'fault'): break
            time.sleep(.02)
        self.assertEqual(loaded['tasks']['first']['status'], 'completed', str([(e.get('error'), e.get('result'), e.get('log')) for e in loaded['executions']]))
        self.assertEqual(loaded['records']['result'][-1]['value'], 'receiver')
        self.assertEqual(loaded['executions'][0]['implementation']['command'], command)

    def test_recipient_can_configure_the_declared_route_agent(self):
        doc = document()
        doc['loop_definition']['flow_agent'] = {'kind': 'agent', 'command': ['author-cli']}
        key = install(self.store, make_archive(doc))['key']
        saved = read(self.store,key)
        write(self.store,key,{'flow_agent':{'command':['recipient-cli']}},saved['revision'])
        run = self.store.create(key,'Verify local route settings')
        self.assertEqual(run['implementations']['$flow_agent']['options']['default']['command'],['recipient-cli'])

    def test_start_run_config_overlay_and_agent_executor_do_not_mutate_disk_config(self):
        doc = document()
        doc['loop_definition']['defaults'] = {'dataset': '/author/default', 'lr': 1e-4}
        doc['loop_definition']['flow_agent'] = {'kind': 'agent', 'command': ['codex', 'exec', '-']}
        doc['loop_definition']['nodes']['train'] = {
            'instructions': 'Train on cluster', 'inputs': {}, 'outputs': {'done': {'record_type': 'flag'}},
        }
        doc['implementations'] = {
            'initialize': {
                'options': {
                    'default': {'kind': 'agent', 'command': ['codex', 'exec', '-']},
                    'alt': {'kind': 'agent', 'command': ['codex', 'exec', '-']},
                },
                'default': 'default',
            },
            'finish': {
                'options': {
                    'default': {'kind': 'agent', 'command': ['codex', 'exec', '-'], 'executor': 'cluster-agent'},
                    'delegated': {'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'specialist'}},
                },
                'default': 'default',
            },
            'train': {
                'options': {
                    'default': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']},
                },
                'default': 'default',
            },
        }
        key = install(self.store, make_archive(doc))['key']
        saved = read(self.store, key)
        disk_config = {'inputs': {'dataset': '/recipient/shared'}}
        write(self.store, key, disk_config, saved['revision'])
        config_file = Path(read(self.store, key)['path'])
        disk_bytes_before = config_file.read_bytes()

        tools = PlatformTools(self.store)
        with self.assertRaises(Invalid):
            tools.call('start_run', {
                'request_id': 'bad-exec', 'key': key, 'title': 'Bad executor', 'agent_executor': 'bad id!',
            })
        # Syntactically valid but unregistered executor must fail immediately in start_run before creating a Run.
        with self.assertRaisesRegex(Invalid, 'Unknown executor: unregistered-exec'):
            tools.call('start_run', {
                'request_id': 'missing-exec', 'key': key, 'title': 'Unregistered executor',
                'agent_executor': 'unregistered-exec',
            })
        self.assertEqual(self.store.list(), [])

        from loop_anything.runtime.executors import Executors
        Executors(self.store).register({'id': 'alice-mac', 'name': 'Alice Mac', 'owner': 'alice'})

        overlay = {
            'inputs': {'dataset': '/alice/run-1'},
            'bindings': {'initialize': 'alt'},
            'implementations': {'initialize': {'alt': {'cwd': str(self.root)}}},
            'agent_models': {'default': 'gpt-6.2-sol'},
        }
        started = tools.call('start_run', {
            'request_id': 'run-overlay-1', 'key': key, 'title': 'Alice isolated run',
            'config': overlay, 'agent_executor': 'alice-mac',
        })
        self.assertEqual(config_file.read_bytes(), disk_bytes_before)

        reloaded = Store(self.store.filename).get(started['run_id'])
        self.assertEqual(reloaded['inputs'], {'dataset': '/alice/run-1', 'lr': 1e-4})
        self.assertEqual(reloaded['settings']['bindings']['initialize'], 'alt')
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['cwd'], str(self.root))
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['initialize']['options']['default']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['initialize']['options']['alt']['agent_model'], 'gpt-6.2-sol')
        self.assertEqual(reloaded['implementations']['$flow_agent']['options']['default']['executor'], 'alice-mac')
        self.assertEqual(reloaded['implementations']['finish']['options']['default']['executor'], 'cluster-agent')
        self.assertNotIn('executor', reloaded['implementations']['finish']['options']['delegated'])
        self.assertNotIn('executor', reloaded['implementations']['train']['options']['default'])
        self.assertEqual(reloaded['run_overlay'], {'agent_executor': 'alice-mac'})
        self.assertEqual(reloaded['configuration']['config'], disk_config)
        self.assertEqual(reloaded['configuration']['run_overlay'], overlay)

        # Explicit config candidate executor / clear and explicit start_run(bindings/inputs) win over defaults.
        started_priority = tools.call('start_run', {
            'request_id': 'run-overlay-2', 'key': key, 'title': 'Priority check',
            'inputs': {'dataset': '/explicit/arg'},
            'bindings': {'initialize': 'default'},
            'config': {
                'inputs': {'dataset': '/from/overlay'},
                'bindings': {'initialize': 'alt'},
                'implementations': {
                    'initialize': {
                        'default': {'executor': 'bob-devbox'},
                        'alt': {'clear': ['executor']},
                    },
                },
            },
            'agent_executor': 'alice-mac',
        })
        prio_run = Store(self.store.filename).get(started_priority['run_id'])
        self.assertEqual(prio_run['inputs']['dataset'], '/explicit/arg')
        self.assertEqual(prio_run['settings']['bindings']['initialize'], 'default')
        self.assertEqual(prio_run['implementations']['initialize']['options']['default']['executor'], 'bob-devbox')
        self.assertNotIn('executor', prio_run['implementations']['initialize']['options']['alt'])
        self.assertEqual(prio_run['implementations']['$flow_agent']['options']['default']['executor'], 'alice-mac')

        # Empty string or null disables agent_executor without error; disk config still untouched.
        for req_id, val in (('opt-out-empty', ''), ('opt-out-null', None)):
            plain = tools.call('start_run', {
                'request_id': req_id, 'key': key, 'title': 'No agent executor', 'agent_executor': val,
            })
            plain_run = self.store.get(plain['run_id'])
            self.assertNotIn('executor', plain_run['implementations']['initialize']['options']['default'])
            self.assertEqual(plain_run['inputs']['dataset'], '/recipient/shared')
        self.assertEqual(config_file.read_bytes(), disk_bytes_before)

        # Commandless interactive entry (and commandless flow_agent awaiting acquire_run) are skipped by
        # apply_agent_executor, whereas an explicitly pinned executor without command is not converted to caller interactive ownership.
        manual_doc = document()
        manual_doc['loop_definition']['flow_agent'] = {'kind': 'agent'}
        manual_doc['implementations'] = {'initialize': {'options': {'default': {'kind': 'agent'}}, 'default': 'default'}}
        manual_key = install(self.store, make_archive(manual_doc))['key']
        interactive = tools.call('start_run', {
            'request_id': 'manual-entry-with-exec', 'key': manual_key, 'title': 'Interactive entry',
            'agent_executor': 'alice-mac',
        })
        self.assertEqual(interactive['entry_task_id'], 'first')
        self.assertTrue(interactive['token'])
        manual_run = self.store.get(interactive['run_id'])
        self.assertNotIn('executor', manual_run['implementations']['initialize']['options']['default'])
        self.assertNotIn('executor', manual_run['implementations']['$flow_agent']['options']['default'])

        explicit_exec_doc = document()
        explicit_exec_doc['implementations'] = {
            'initialize': {'options': {'default': {'kind': 'agent', 'executor': 'alice-mac'}}, 'default': 'default'},
        }
        explicit_exec_key = install(self.store, make_archive(explicit_exec_doc))['key']
        not_interactive = tools.call('start_run', {
            'request_id': 'pinned-exec-entry', 'key': explicit_exec_key, 'title': 'Pinned executor entry',
        })
        self.assertNotIn('entry_task_id', not_interactive)
        self.assertNotIn('token', not_interactive)
