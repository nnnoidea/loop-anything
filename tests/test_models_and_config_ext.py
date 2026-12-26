"""Unit tests for env-backed models, multi-CLI adapters, skill_addendum, and MemoryProvider hooks."""
import copy
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.configuration import apply, effective, read, read_models, write, write_models
from loop_anything.packaging.packages import install, make_archive
from loop_anything.runtime import agent_models, shared_resources, web_assignments, work
from loop_anything.runtime.agent_models import (
    CLI_ADAPTERS,
    DEFAULT_MODEL_ENV,
    annotate,
    default_model,
    describe,
    effective_model,
    launch_command,
    mode,
    validate,
    validate_model_flag,
)
from loop_anything.runtime.agent_prompt import (
    author_context,
    render_prompt,
    task_context,
    task_material,
)
from loop_anything.runtime.engine import Engine
from loop_anything.runtime.flow_agent import NODE as FLOW_NODE
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.shared_resources import (
    MemoryProvider,
    clear_memory_providers,
    get_memory_provider,
    list_memory_providers,
    query_memory_context,
    record_memory_event,
    register_memory_provider,
    unregister_memory_provider,
)
from loop_anything.runtime.store import Store


def _sample_doc(*, with_flow_agent=True):
    bp = {
        'id': 'multi-cli-loop',
        'version': '1.0',
        'name': 'Multi-CLI Reusable Loop',
        'handbook': {'instructions': 'Follow node instructions and record clear evidence.'},
        'defaults': {'dataset': '/default/data'},
        'records': {'result': {'type': 'string'}},
        'nodes': {
            'plan': {
                'label': 'Plan',
                'instructions': 'Draft a concrete experiment plan.',
                'inputs': {},
                'outputs': {'result': {'record_type': 'result'}},
            },
            'review': {
                'label': 'Review',
                'instructions': 'Review experiment metrics and decide next step.',
                'inputs': {},
                'outputs': {'result': {'record_type': 'result'}},
            },
        },
        'entry': 'plan',
        'seed': {
            'id': 'first',
            'node': 'plan',
            'inputs': {},
            'outputs': {'result': {'id': 'result'}},
        },
    }
    if with_flow_agent:
        bp['flow_agent'] = {'kind': 'agent', 'command': ['claude', '-p', '-']}
    impls = {
        'plan': {
            'options': {
                'codex': {'kind': 'agent', 'command': ['codex', 'exec', '-']},
                'claude': {'kind': 'agent', 'command': ['claude', '-p', '-']},
                'gemini': {'kind': 'agent', 'command': ['gemini', '-p', '-']},
                'custom': {'kind': 'agent', 'command': ['my-agent', 'run', '-'], 'model_flag': '--llm-model'},
                'script': {'kind': 'command', 'command': [sys.executable, '-c', 'print(1)']},
            },
            'default': 'claude',
        },
        'review': {
            'options': {
                'default': {'kind': 'agent', 'command': ['gemini', '-m', 'gemini-2.5-flash', '-p', '-']},
            },
            'default': 'default',
        },
    }
    return {'loop_definition': bp, 'implementations': impls}


class DefaultModelAndMultiCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
            DEFAULT_MODEL_ENV: '',
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'runs.db')
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        gc.collect()
        self.tmp.cleanup()

    def test_env_backed_default_model_none_and_string(self):
        self.assertIsNone(default_model())
        self.assertIsNone(agent_models.DEFAULT_MODEL)

        doc = _sample_doc()
        info = describe(doc, {})
        self.assertIsNone(info['fallback'])
        self.assertIsNone(info['default'])
        self.assertIsNone(info['nodes']['plan']['models']['codex'])
        self.assertIsNone(info['nodes']['plan']['models']['claude'])
        self.assertIsNone(info['nodes']['plan']['models']['gemini'])
        self.assertIsNone(info['nodes']['plan']['models']['custom'])
        self.assertEqual(info['nodes']['review']['models']['default'], 'gemini-2.5-flash')

        # annotate() omits agent_model when fallback is None and no explicit model exists
        cloned = copy.deepcopy(doc)
        annotate(cloned, {}, None)
        self.assertNotIn('agent_model', cloned['implementations']['plan']['options']['codex'])
        self.assertNotIn('agent_model', cloned['implementations']['plan']['options']['claude'])
        self.assertEqual(cloned['implementations']['review']['options']['default']['agent_model'], 'gemini-2.5-flash')

        # Environment variable dynamically controls DEFAULT_MODEL and describe() fallback
        with patch.dict(os.environ, {DEFAULT_MODEL_ENV: '  claude-sonnet-4-5  '}):
            self.assertEqual(default_model(), 'claude-sonnet-4-5')
            self.assertEqual(agent_models.DEFAULT_MODEL, 'claude-sonnet-4-5')
            from loop_anything.runtime.agent_models import DEFAULT_MODEL as imported_default
            self.assertEqual(imported_default, 'claude-sonnet-4-5')
            env_info = describe(doc, {})
            self.assertEqual(env_info['fallback'], 'claude-sonnet-4-5')
            self.assertEqual(env_info['nodes']['plan']['models']['claude'], 'claude-sonnet-4-5')
            self.assertEqual(env_info['nodes']['review']['models']['default'], 'gemini-2.5-flash')

        # patch.object works cleanly with module-level __getattr__ and restores afterwards
        with patch.object(agent_models, 'DEFAULT_MODEL', 'patched-model'):
            self.assertEqual(agent_models.DEFAULT_MODEL, 'patched-model')
            self.assertEqual(describe(doc, {})['fallback'], 'patched-model')
        self.assertIsNone(agent_models.DEFAULT_MODEL)

    def test_validate_and_effective_model_with_none(self):
        doc = _sample_doc()
        validate(doc, {})
        validate(doc, {'default': None, 'nodes': {'plan': None, FLOW_NODE: 'claude-opus-4-1'}})
        for bad in (
            {'default': ''},
            {'default': 'has space'},
            {'default': '--flag'},
            {'nodes': {'nonexistent': 'm1'}},
            {'unknown': 'x'},
        ):
            with self.assertRaises(Invalid):
                validate(doc, bad)

        cfg = doc['implementations']['plan']['options']['claude']
        self.assertIsNone(effective_model(cfg, 'plan', {}, None))
        self.assertEqual(effective_model(cfg, 'plan', {}, 'fallback-m'), 'fallback-m')
        self.assertEqual(effective_model(cfg, 'plan', {'default': 'loop-m'}, 'fallback-m'), 'loop-m')
        self.assertEqual(effective_model(cfg, 'plan', {'default': 'loop-m', 'nodes': {'plan': 'node-m'}}, 'fallback-m'), 'node-m')

    def test_cli_adapters_mode_and_launch_command(self):
        self.assertEqual(set(CLI_ADAPTERS), {'codex', 'claude', 'gemini'})

        # mode() classification
        self.assertEqual(mode({'kind': 'agent', 'command': ['codex', 'exec', '-']}), 'managed')
        self.assertEqual(mode({'kind': 'agent', 'command': ['C:\\tools\\claude.exe', '-p', '-']}), 'managed')
        self.assertEqual(mode({'kind': 'agent', 'command': ['/usr/local/bin/gemini', '-p', '-']}), 'managed')
        self.assertEqual(mode({'kind': 'agent', 'command': ['my-cli', 'run'], 'model_flag': '-m'}), 'managed')
        self.assertEqual(mode({'kind': 'agent', 'command': ['my-cli', 'run']}), 'executor')
        self.assertEqual(mode({'kind': 'agent', 'command': [sys.executable, '-c', 'pass'], 'agent_cli': 'codex'}), 'executor')
        self.assertEqual(mode({'kind': 'agent', 'command': ['claude', '-p', '-'], 'agent_cli': 'custom'}), 'executor')
        self.assertEqual(mode({'kind': 'agent', 'dispatch': {'location': 'group', 'agent_id': 'a'}}), 'delegated')
        self.assertEqual(mode({'kind': 'agent'}), 'manual')

        # codex injection + replacement + separator preservation
        self.assertEqual(
            launch_command(['codex', 'exec', '-'], 'o3-mini'),
            ['codex', 'exec', '--model', 'o3-mini', '-'],
        )
        self.assertEqual(
            launch_command(['codex', 'exec', '-'], None),
            ['codex', 'exec', '-'],
        )

        # claude injection, replacement, idempotency, and separator preservation
        self.assertEqual(
            launch_command(['claude', '-p', '-'], 'claude-sonnet-4-5'),
            ['claude', '--model', 'claude-sonnet-4-5', '-p', '-'],
        )
        self.assertEqual(
            launch_command(['claude', '--model=old-m', '-p', '--', '--model', 'literal'], 'claude-opus-4-1'),
            ['claude', '--model', 'claude-opus-4-1', '-p', '--', '--model', 'literal'],
        )
        exact_claude = ['claude', '--model', 'claude-sonnet-4-5', '-p', '-']
        self.assertEqual(launch_command(exact_claude, 'claude-sonnet-4-5'), exact_claude)

        # gemini injection, -m / --model replacement, and separator preservation
        self.assertEqual(
            launch_command(['gemini', '-p', '-'], 'gemini-2.5-pro'),
            ['gemini', '--model', 'gemini-2.5-pro', '-p', '-'],
        )
        self.assertEqual(
            launch_command(['gemini', '-m', 'gemini-2.5-flash', '-p', '--', '-m', 'keep'], 'gemini-2.5-pro'),
            ['gemini', '--model', 'gemini-2.5-pro', '-p', '--', '-m', 'keep'],
        )
        exact_gemini = ['gemini', '-m=gemini-2.5-pro', '-p', '-']
        self.assertEqual(launch_command(exact_gemini, 'gemini-2.5-pro'), exact_gemini)

        # custom CLI via model_flag (long and short)
        self.assertEqual(
            launch_command(['my-agent', 'run', '-'], 'local-70b', model_flag='--llm-model'),
            ['my-agent', 'run', '--llm-model', 'local-70b', '-'],
        )
        self.assertEqual(
            launch_command(['python', 'agent.py'], 'local-70b', model_flag='-m'),
            ['python', 'agent.py', '-m', 'local-70b'],
        )
        self.assertEqual(
            launch_command(['my-agent', '-m', 'old', 'run', '--', '-m', 'literal'], 'new', model_flag='-m'),
            ['my-agent', '-m', 'new', 'run', '--', '-m', 'literal'],
        )
        self.assertEqual(
            launch_command(['my-agent', '--model=same', 'run'], 'same', config={'model_flag': '--model'}),
            ['my-agent', '--model=same', 'run'],
        )
        for bad_flag in ('', 'model', '--model=foo', '--bad flag', '---', '-ab', 123):
            with self.assertRaises(Invalid):
                validate_model_flag(bad_flag)

    def test_end_to_end_multi_cli_package_models_and_engine(self):
        doc = _sample_doc()
        key = install(self.store, make_archive(doc))['key']

        # With LOOP_ANYTHING_DEFAULT_MODEL unset, claude/codex/custom have no forced model
        baseline = read_models(self.store, key)
        self.assertIsNone(baseline['fallback'])
        self.assertIsNone(baseline['nodes']['plan']['models']['claude'])
        self.assertIsNone(baseline['nodes']['plan']['models']['custom'])
        self.assertEqual(baseline['nodes']['review']['models']['default'], 'gemini-2.5-flash')

        # Save multi-CLI model config and custom model_flag override
        write(self.store, key, {
            'implementations': {
                'plan': {
                    'wrapped': {'kind': 'agent', 'command': ['wrapper-cli', 'exec', '-'], 'model_flag': '-m'},
                },
            },
            'agent_models': {
                'default': 'claude-sonnet-4-5',
                'nodes': {'review': 'gemini-2.5-pro', FLOW_NODE: 'claude-opus-4-1'},
            },
        })
        run = self.store.create(key, 'multi-cli run')
        engine = Engine(self.store)
        try:
            plan_opts = run['implementations']['plan']['options']
            self.assertEqual(engine.implementation(plan_opts['claude'])['command'], ['claude', '--model', 'claude-sonnet-4-5', '-p', '-'])
            self.assertEqual(engine.implementation(plan_opts['gemini'])['command'], ['gemini', '--model', 'claude-sonnet-4-5', '-p', '-'])
            self.assertEqual(engine.implementation(plan_opts['codex'])['command'], ['codex', 'exec', '--model', 'claude-sonnet-4-5', '-'])
            self.assertEqual(engine.implementation(plan_opts['custom'])['command'], ['my-agent', 'run', '--llm-model', 'claude-sonnet-4-5', '-'])
            self.assertEqual(engine.implementation(plan_opts['wrapped'])['command'], ['wrapper-cli', 'exec', '-m', 'claude-sonnet-4-5', '-'])
            review_opt = run['implementations']['review']['options']['default']
            self.assertEqual(engine.implementation(review_opt)['command'], ['gemini', '--model', 'gemini-2.5-pro', '-p', '-'])
            flow_opt = run['implementations'][FLOW_NODE]['options']['default']
            self.assertEqual(engine.implementation(flow_opt)['command'], ['claude', '--model', 'claude-opus-4-1', '-p', '-'])
        finally:
            engine.close()

        # model_flag rejected on non-agent candidate and invalid syntax rejected
        with self.assertRaises(Invalid):
            apply(doc, {'implementations': {'plan': {'script': {'model_flag': '--model'}}}})
        with self.assertRaises(Invalid):
            apply(doc, {'implementations': {'plan': {'claude': {'model_flag': 'not-a-flag'}}}})

        # write_models works cleanly with unset DEFAULT_MODEL
        updated_models = write_models(self.store, key, {'default': 'gemini-2.5-pro'})
        self.assertEqual(updated_models['default'], 'gemini-2.5-pro')
        self.assertEqual(updated_models['nodes']['plan']['models']['gemini'], 'gemini-2.5-pro')

    def test_web_assignments_graceful_when_default_model_none_or_env_set(self):
        doc = _sample_doc()
        key = install(self.store, make_archive(doc))['key']
        self.store.create(key, 'review target run')
        # Unset env -> model is None and --model is omitted on launch
        created = web_assignments.start(self.store, {'kind': 'review', 'loop_key': key, 'created_to': 9999999999, 'request_id': 'req-none'})
        with self.store.connection() as db:
            session = work.get(db, 'session', created['id'])
        self.assertIsNone(session['assignment']['model'])
        cfg, _ = web_assignments.launch(self.store, session, {})
        self.assertNotIn('--model', cfg['command'])

        # Removed 'plan' kind and explicit invalid models are rejected
        with self.assertRaises(Invalid):
            web_assignments.start(self.store, {'kind': 'plan', 'text': 'Check queue', 'request_id': 'req-plan'})
        with self.assertRaises(Invalid):
            web_assignments.start(self.store, {'kind': 'review', 'loop_key': key, 'created_to': 9999999999, 'request_id': 'req-bad', 'model': ''})
        with self.assertRaises(Invalid):
            web_assignments.start(self.store, {'kind': 'review', 'loop_key': key, 'created_to': 9999999999, 'request_id': 'req-bad2', 'model': '--flag'})

        # Env-backed default model -> picked up live and passed to launch
        with patch.dict(os.environ, {DEFAULT_MODEL_ENV: 'gpt-5.4-mini'}):
            created_env = web_assignments.start(self.store, {'kind': 'review', 'loop_key': key, 'created_to': 9999999999, 'request_id': 'req-env'})
            with self.store.connection() as db:
                session_env = work.get(db, 'session', created_env['id'])
            self.assertEqual(session_env['assignment']['model'], 'gpt-5.4-mini')
            cfg_env, _ = web_assignments.launch(self.store, session_env, {})
            self.assertIn('--model', cfg_env['command'])
            self.assertIn('gpt-5.4-mini', cfg_env['command'])


class SkillAddendumTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
            DEFAULT_MODEL_ENV: '',
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'runs.db')
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        gc.collect()
        self.tmp.cleanup()

    def test_skill_addendum_config_overlay_validation_and_prompt_rendering(self):
        doc = _sample_doc(with_flow_agent=True)
        key = install(self.store, make_archive(doc))['key']

        # Baseline without addendum omits skill_addendum from context
        base_run = self.store.create(key, 'baseline')
        base_ctx = author_context(self.store, key, base_run['loop_definition'], 'plan')
        self.assertNotIn('skill_addendum', base_ctx)

        # Loop-level loop-configs/<key>.json skill_addendum for normal nodes and $flow_agent
        loop_cfg = {
            'skill_addendum': {
                'plan': 'Team A: always verify dataset checksum before proposing hyperparameters.',
                'review': 'Team A: require at least 3 seeds before declaring a win.',
                FLOW_NODE: 'Team A: escalate to human review if regression exceeds 1%.',
            },
        }
        write(self.store, key, loop_cfg)
        config_path = Path(read(self.store, key)['path'])
        disk_before = config_path.read_bytes()

        # Per-Run overlay overrides one node, clears another, keeps untouched node
        tools = PlatformTools(self.store)
        started = tools.call('start_run', {
            'request_id': 'run-addendum-1',
            'key': key,
            'title': 'Team B isolated override',
            'config': {
                'skill_addendum': {
                    'plan': 'Team B: prioritize latency under 20ms.',
                    'review': '',
                },
            },
        })
        self.assertEqual(config_path.read_bytes(), disk_before)

        reloaded = Store(self.store.filename).get(started['run_id'])
        self.assertEqual(
            reloaded['loop_definition']['skill_addendum'],
            {
                'plan': 'Team B: prioritize latency under 20ms.',
                FLOW_NODE: 'Team A: escalate to human review if regression exceeds 1%.',
            },
        )

        # Surface cleanly via author_context, task_material, task_context, and render_prompt
        plan_author_ctx = author_context(self.store, key, reloaded['loop_definition'], 'plan')
        self.assertEqual(plan_author_ctx['skill_addendum'], 'Team B: prioritize latency under 20ms.')
        self.assertEqual(plan_author_ctx['instructions'], 'Draft a concrete experiment plan.')

        review_author_ctx = author_context(self.store, key, reloaded['loop_definition'], 'review')
        self.assertNotIn('skill_addendum', review_author_ctx)

        flow_author_ctx = author_context(self.store, key, reloaded['loop_definition'], FLOW_NODE)
        self.assertEqual(flow_author_ctx['skill_addendum'], 'Team A: escalate to human review if regression exceeds 1%.')

        execution = {
            'id': 'exec-1',
            'task_id': 'first',
            'node': 'plan',
            'inputs': {},
            'sources': {},
            'parameters': {},
            'token': 'tok-1',
            'implementation': reloaded['implementations']['plan']['options']['claude'],
        }
        mat = task_material(self.store, reloaded, execution)
        self.assertEqual(mat['skill_addendum'], 'Team B: prioritize latency under 20ms.')

        ctx = task_context(self.store, reloaded, execution, 'http://127.0.0.1:8000', 'first')
        self.assertEqual(ctx['skill_addendum'], 'Team B: prioritize latency under 20ms.')
        rendered = render_prompt(execution['implementation'], 'task', ctx)
        self.assertIn('Team B: prioritize latency under 20ms.', rendered)
        self.assertIn('"skill_addendum"', rendered)

        # Validation rejects invalid shapes/targets
        for bad_cfg in (
            {'skill_addendum': 'not-a-dict'},
            {'skill_addendum': {'unknown_node': 'hi'}},
            {'skill_addendum': {'plan': 123}},
            {'skill_addendum': {'plan': 'bad\x00text'}},
        ):
            with self.assertRaises(Invalid):
                apply(doc, bad_cfg)

        no_flow_doc = _sample_doc(with_flow_agent=False)
        with self.assertRaises(Invalid):
            apply(no_flow_doc, {'skill_addendum': {FLOW_NODE: 'should fail without flow_agent'}})

        # effective() merges base and run_config cleanly with None clearing
        merged = effective(
            doc, None,
            {'skill_addendum': {'plan': 'base plan', 'review': 'base review'}},
            run_config={'skill_addendum': {'plan': None}},
        )
        self.assertEqual(merged['loop_definition']['skill_addendum'], {'review': 'base review'})


class MemoryProviderHookTests(unittest.TestCase):
    def setUp(self):
        clear_memory_providers()
        self.addCleanup(clear_memory_providers)
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {
            'LOOP_ANYTHING_IDENTITY_DIR': str(self.root / 'identity'),
            'LOOP_ANYTHING_SPACES': str(self.root / 'spaces.json'),
            DEFAULT_MODEL_ENV: '',
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(self.root / 'runs.db')
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        clear_memory_providers()
        gc.collect()
        self.tmp.cleanup()

    def test_noop_by_default(self):
        self.assertEqual(list_memory_providers(), [])
        self.assertEqual(query_memory_context(node_id='plan', loop_key='k'), [])
        self.assertEqual(record_memory_event('task.completed', {'metric': 0.91}), [])

        doc = _sample_doc()
        key = install(self.store, make_archive(doc))['key']
        run = self.store.create(key, 'noop memory run')
        execution = {
            'id': 'exec-1',
            'task_id': 'first',
            'node': 'plan',
            'inputs': {},
            'sources': {},
            'parameters': {},
            'token': 'tok-1',
            'implementation': run['implementations']['plan']['options']['claude'],
        }
        ctx = task_context(self.store, run, execution, 'http://127.0.0.1:8000', 'first')
        self.assertNotIn('memory_context', ctx)

    def test_register_query_record_priority_and_fault_isolation(self):
        seen_reads = []
        seen_writes = []

        meta_b = register_memory_provider(
            'exp-memory-b',
            on_read=lambda q: (seen_reads.append(('b', q['node_id'])), [{'summary': 'Prior lr=1e-4 diverged'}])[1],
            on_write=lambda e: (seen_writes.append(('b', e['event_type'], e['payload'])), {'saved': True})[1],
            description='Secondary memory backend',
            priority=20,
        )
        self.assertEqual(meta_b['name'], 'exp-memory-b')
        self.assertTrue(meta_b['has_read'])
        self.assertTrue(meta_b['has_write'])

        provider_a = MemoryProvider(
            'exp-memory-a',
            on_read=lambda q: (seen_reads.append(('a', q['node_id'])), 'Always warm up for 500 steps')[1],
            description='Primary read-only memory backend',
            priority=10,
        )
        register_memory_provider(provider_a)

        # Duplicate registration fails unless replace=True
        with self.assertRaises(Conflict):
            register_memory_provider('exp-memory-a', on_read=lambda q: None)
        register_memory_provider('exp-memory-a', on_read=lambda q: (seen_reads.append(('a', q['node_id'])), 'Warmup 500 steps')[1], priority=10, replace=True)

        self.assertEqual([p['name'] for p in list_memory_providers()], ['exp-memory-a', 'exp-memory-b'])
        self.assertIsNotNone(get_memory_provider('exp-memory-b'))

        # Read-time assembly inside task_context()
        doc = _sample_doc()
        key = install(self.store, make_archive(doc))['key']
        run = self.store.create(key, 'memory integrated run')
        execution = {
            'id': 'exec-1',
            'task_id': 'first',
            'node': 'plan',
            'inputs': {'lr': 3e-4},
            'sources': {},
            'parameters': {},
            'token': 'tok-1',
            'implementation': run['implementations']['plan']['options']['claude'],
        }
        ctx = task_context(self.store, run, execution, 'http://127.0.0.1:8000', 'first')
        self.assertEqual(seen_reads, [('a', 'plan'), ('b', 'plan')])
        self.assertEqual(ctx['memory_context'], [
            {'provider': 'exp-memory-a', 'text': 'Warmup 500 steps'},
            {'provider': 'exp-memory-b', 'summary': 'Prior lr=1e-4 diverged'},
        ])

        # Provider filtering
        filtered = query_memory_context(node_id='review', providers=['exp-memory-b'])
        self.assertEqual(filtered, [{'provider': 'exp-memory-b', 'summary': 'Prior lr=1e-4 diverged'}])

        # Write-time distillation hook
        receipts = record_memory_event(
            'experiment.distilled',
            {'outcome': 'improved', 'delta': 0.04},
            store=self.store,
            loop_key=key,
            node_id='review',
            run_id=run['id'],
            timeline_id=run['timeline_id'],
            task_id='first',
            execution_id='exec-1',
        )
        self.assertEqual(receipts, [{'provider': 'exp-memory-b', 'ok': True, 'result': {'saved': True}}])
        self.assertEqual(seen_writes, [('b', 'experiment.distilled', {'outcome': 'improved', 'delta': 0.04})])

        # Fault isolation when a provider raises
        def broken_read(_q):
            raise RuntimeError('backend timeout')

        def broken_write(_e):
            raise RuntimeError('write failed')

        register_memory_provider('broken-hook', on_read=broken_read, on_write=broken_write, priority=5)
        items = query_memory_context(node_id='plan')
        self.assertEqual(len(items), 2)  # healthy providers still returned
        with self.assertRaises(RuntimeError):
            query_memory_context(node_id='plan', strict=True)

        write_receipts = record_memory_event('task.done', {'ok': True})
        self.assertEqual(write_receipts[0]['provider'], 'broken-hook')
        self.assertFalse(write_receipts[0]['ok'])
        self.assertIn('write failed', write_receipts[0]['error'])
        self.assertTrue(write_receipts[1]['ok'])
        with self.assertRaises(RuntimeError):
            record_memory_event('task.done', {'ok': True}, strict=True)

        # Unregister & validation edge cases
        self.assertTrue(unregister_memory_provider('broken-hook'))
        self.assertFalse(unregister_memory_provider('broken-hook'))
        for bad_name in ('', 'UpperCase', 'bad name', '-leading'):
            with self.assertRaises(Invalid):
                register_memory_provider(bad_name, on_read=lambda q: None)
        with self.assertRaises(Invalid):
            register_memory_provider('empty-hook')
        with self.assertRaises(Invalid):
            register_memory_provider('non-callable', on_read='nope')
        with self.assertRaises(Invalid):
            record_memory_event('', {})


if __name__ == '__main__':
    unittest.main()
