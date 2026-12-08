import tempfile
import unittest
from pathlib import Path

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.packaging.packages import make_archive, read_archive
from loop_anything.runtime.agent_prompt import receiver_context
from loop_anything.runtime.model import Conflict, Invalid
from loop_anything.runtime.shared_resources import set_resource
from loop_anything.runtime.store import Store
from tests.runtime_fixture import runtime_run, seeded_draft


class SharedResourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'platform.sqlite3')
        self.tools = PlatformTools(self.store)

    def test_registration_saves_metadata_and_preserves_optional_preview(self):
        fields = {'resource_id': 'team-guide', 'revision': 0, 'name': 'Team guide',
                  'location': 'https://example.invalid/guides', 'skill': '/unmounted/team/SKILL.md'}
        preview = {'summary': 'A curated excerpt', 'facts': [{'label': 'Pages', 'value': '5'}]}
        created = set_resource(self.store, dict(fields, preview=preview))
        self.assertEqual(created['location_kind'], 'url')
        self.assertEqual(created['skill_kind'], 'path')
        self.assertNotIn('preview', self.tools.call('resources', {})['resources'][0])
        revision = set_resource(self.store, dict(fields, revision=1, name='New name'))
        self.assertEqual(revision['preview'], preview)
        self.assertEqual(revision['revision'], 2)
        with self.assertRaises(Conflict):
            set_resource(self.store, dict(fields, revision=1))
        with self.assertRaises(Invalid):
            set_resource(self.store, dict(fields, revision=2, location='javascript:alert(1)'))
        self.assertFalse(self.tools.respond('set_resource', dict(fields, revision=2))['ok'])
        self.assertEqual(self.tools.call('resources', {'resource_id': fields['resource_id']})['resource'], revision)

    def test_packages_carry_ids_and_tasks_resolve_on_the_current_platform(self):
        draft = seeded_draft(self.tools, {'name': 'Uses a shared resource'})
        draft = self.tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
                                            'handbook': 'Consult the registered resource when relevant.'})
        args = {'action': 'put_node', 'draft_id': draft['draft_id'], 'revision': draft['revision'], 'node_id': 'initialize'}
        duplicate = self.tools.respond('edit_loop', dict(args, resources=['inventory', 'inventory']))
        self.assertFalse(duplicate['ok'])
        edited = self.tools.call('edit_loop', dict(args, resources=['inventory', 'elsewhere']))
        item = self.tools.call('read_loop', {'draft_id': draft['draft_id']})['loop']
        manifest = read_archive(make_archive({key: item[key] for key in ('loop_definition', 'implementations')}))[0]
        self.assertIn('shared_resources', manifest['requires'])
        self.assertEqual(manifest['loop_definition']['nodes']['initialize']['resources'], ['inventory', 'elsewhere'])
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': edited['revision']})['key']
        started = runtime_run(self.store, {'key': key, 'title': 'Resolve source references'})
        task_args = {'run_id': started['run_id'], 'token': started['token'], 'task_id': started['entry_task_id']}
        before = self.tools.call('read_task', task_args)['resources']
        self.assertEqual([entry['status'] for entry in before], ['missing', 'missing'])
        set_resource(self.store, {'resource_id': 'inventory', 'revision': 0, 'name': 'Inventory',
                     'location': '/source/team/inventory', 'skill': 'https://example.invalid/SKILL.md',
                     'preview': {'summary': 'Only present in the browser preview'}})
        resources = self.tools.call('read_task', task_args)['resources']
        self.assertEqual([entry['status'] for entry in resources], ['registered', 'missing'])
        self.assertNotIn('preview', resources[0])
        remote = receiver_context({'resources': resources}, '/source/team', '/receiver/team')
        self.assertEqual(remote['resources'][0]['location'], '/receiver/team/inventory')
        self.assertEqual(remote['resources'][0]['skill'], resources[0]['skill'])
        self.assertEqual(resources[0]['location'], '/source/team/inventory')

        # Detail read exposes referencing Loops and nodes without mutating the resource payload
        detail = self.tools.call('resources', {'resource_id': 'inventory'})
        self.assertEqual(len(detail['used_by']), 2)  # installed + draft both reference inventory
        self.assertTrue(any(u['kind'] == 'installed' and u['nodes'][0]['id'] == 'initialize' for u in detail['used_by']))
        self.assertEqual(self.tools.call('resources', {})['usage']['inventory'], 1)

    def test_agent_can_register_and_refresh_preview_with_evidence_links(self):
        created = self.tools.call('resources', {
            'action': 'set', 'resource_id': 'exp-playbook', 'revision': 0,
            'name': 'Experience Playbook', 'description': 'Empirical lessons across runs',
            'location': '/shared/playbook', 'skill': '/shared/playbook/SKILL.md',
        })['resource']
        self.assertEqual(created['revision'], 1)

        updated = self.tools.call('resources', {
            'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 1,
            'preview': {
                'summary': '12 lessons distilled',
                'facts': [{'label': 'Lessons', 'value': '12'}],
                'sections': [{
                    'title': 'Recent findings',
                    'items': [{
                        'title': 'Prefer disagreement sampling under tight budget',
                        'text': 'Outperformed self-training across 4 runs.',
                        'timeline_id': 'timeline-abc',
                        'link': '#work/compare?tag=budget-5k',
                        'link_label': 'Compare chart',
                    }],
                }],
            },
        })['resource']
        self.assertEqual(updated['revision'], 2)
        self.assertEqual(updated['location'], '/shared/playbook')
        self.assertEqual(updated['skill'], '/shared/playbook/SKILL.md')
        self.assertEqual(updated['preview']['sections'][0]['items'][0]['timeline_id'], 'timeline-abc')

        # Optimistic revision lock and link scheme validation
        with self.assertRaises(Conflict):
            self.tools.call('resources', {'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 1, 'preview': {}})
        with self.assertRaises(Invalid):
            self.tools.call('resources', {
                'action': 'update_preview', 'resource_id': 'exp-playbook', 'revision': 2,
                'preview': {'sections': [{'title': 'Bad', 'items': [{'title': 'X', 'text': 'Y', 'link': 'javascript:alert(1)'}]}]},
            })

    def test_offline_replay_inherits_shared_resources_read_only(self):
        from loop_anything.runtime.timeline_plan import add_task
        self.tools.call('resources', {
            'action': 'set', 'resource_id': 'exp-playbook', 'revision': 0,
            'name': 'Experience Playbook', 'location': '/shared/playbook', 'skill': '/shared/playbook/SKILL.md',
        })
        draft = seeded_draft(self.tools, {'name': 'Replay with resource'})
        draft = self.tools.call('edit_loop', {'action': 'set_loop', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
                                              'handbook': 'Consult mounted resources when making decisions.'})
        edited = self.tools.call('edit_loop', {
            'action': 'put_node', 'draft_id': draft['draft_id'], 'revision': draft['revision'],
            'node_id': 'initialize', 'resources': ['exp-playbook'],
        })
        edited = self.tools.call('edit_loop', {
            'action': 'set_implementation', 'draft_id': draft['draft_id'], 'revision': edited['revision'],
            'node_id': 'initialize', 'implementation_id': 'agent', 'default': True,
            'kind': 'agent', 'command': ['echo', 'ok'],
        })
        key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['draft_id'], 'revision': edited['revision']})['key']
        started = runtime_run(self.store, {'key': key, 'title': 'Source run'})
        with self.store.edit(started['run_id']) as run:
            tid = started['entry_task_id']
            run['tasks'][tid]['status'] = 'completed'
            run['tasks'][tid]['execution_id'] = 'exec-init-1'
            run['executions'].append({
                'id': 'exec-init-1', 'task_id': tid, 'node': 'initialize', 'attempt': 1,
                'status': 'completed', 'implementation': {'kind': 'agent', 'command': ['echo', 'ok']},
                'outputs': {}, 'started_at': 100.0, 'completed_at': 101.0,
            })
        cap = self.tools.call('check_loop', {
            'mode': 'eval_cases', 'operation': 'capture',
            'run_id': started['run_id'], 'task_id': started['entry_task_id'], 'name': 'Resource context check',
        })
        dry = self.tools.call('check_loop', {'mode': 'replay', 'key': key, 'case_id': cap['case_id'], 'dry_run': True})
        self.assertTrue(dry['passed'])
        self.assertIn('/shared/playbook', dry['results'][0]['prompt'])
        self.assertNotIn('"status": "missing"', dry['results'][0]['prompt'])
