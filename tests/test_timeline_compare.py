import tempfile
import unittest
from pathlib import Path

from loop_anything.interfaces.platform_tools import PlatformTools
from loop_anything.runtime import business_state, observations, timelines
from loop_anything.runtime.model import Invalid
from loop_anything.runtime.store import Store


class TimelineCompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'runs.sqlite3')
        self.tools = PlatformTools(self.store)
        bp = {
            'schema_version': 2,
            'id': 'iter-opt',
            'name': '迭代寻优',
            'version': '1',
            'handbook': {'instructions': 'Iterate until metric improves.'},
            'state': {
                'types': {
                    'judgment': {'mode': 'append', 'summary': ['effect', 'conclusion']},
                    'experiment_result': {'summary': ['action_id', 'metrics', 'result_ref']},
                    'summary_only': {'summary': ['score', 'priority']},
                }
            },
            'records': {'out': {'type': 'object'}},
            'nodes': {
                'work': {
                    'label': '执行',
                    'instructions': 'Run one experiment.',
                    'inputs': {},
                    'outputs': {'out': {'record_type': 'out'}},
                }
            },
        }
        draft = self.store.save_draft(bp, {})
        self.loop_key = self.tools.call('manage_loop', {'action': 'publish', 'draft_id': draft['id'], 'revision': draft['revision']})['key']

    def _add_state(self, timeline_id, typ, ident, value, run_id=None, task_id=None, at=100.0):
        import json
        row = {'type': typ, 'id': ident, 'revision': 1, 'value': value, 'refs': [],
               'run_id': run_id, 'task_id': task_id, 'at': at}
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO work_state VALUES (?,?,?,?,?)',
                       (timeline_id, typ, ident, 1, json.dumps(row, ensure_ascii=False)))
            db.commit()

    def test_tags_create_update_list_filter_and_transfer(self):
        created = self.tools.call('manage_timeline', {
            'action': 'create', 'title': '方案 A', 'objective': '提升识别率', 'constraints': '5k 标注预算',
            'tags': [' 基线对比 ', '5k预算', '基线对比'],
        })['timeline']
        self.assertEqual(created['tags'], ['基线对比', '5k预算'])

        started = self.tools.call('start_run', {
            'request_id': 'req-tag-1', 'key': self.loop_key, 'title': '方案 B',
            'objective': '半监督实验', 'constraints': '5k 标注预算', 'tags': ['基线对比'],
        })
        tl_b = self.tools.call('read_timeline', {'timeline_id': started['timeline_id']})['timeline']
        self.assertEqual(tl_b['tags'], ['基线对比'])

        updated = self.tools.call('manage_timeline', {
            'action': 'set_tags', 'timeline_id': started['timeline_id'], 'tags': ['基线对比', '主动学习'],
        })
        self.assertTrue(updated['changed'])
        self.assertEqual(updated['timeline']['tags'], ['基线对比', '主动学习'])

        listed = self.tools.call('list_timelines', {'tag': '主动学习'})
        self.assertEqual([t['id'] for t in listed['timelines']], [started['timeline_id']])
        self.assertEqual({t['tag']: t['count'] for t in listed['tags']}, {'基线对比': 2, '5k预算': 1, '主动学习': 1})

        exported = self.tools.call('manage_timeline', {'action': 'export', 'timeline_id': started['timeline_id']})['document']
        self.assertEqual(exported['timeline']['tags'], ['基线对比', '主动学习'])
        imported = self.tools.call('manage_timeline', {'action': 'import', 'document': exported, 'request_id': 'imp-tag-1'})['timeline']
        self.assertEqual(imported['tags'], ['基线对比', '主动学习'])

        with self.assertRaises(Invalid):
            self.tools.call('manage_timeline', {'action': 'set_tags', 'timeline_id': created['id'], 'tags': ['x' * 61]})

    def test_compare_timelines_extracts_state_and_observation_metrics(self):
        run_a = self.tools.call('start_run', {
            'request_id': 'cmp-a', 'key': self.loop_key, 'title': '伪标签方案',
            'objective': '用伪标签提升召回', 'constraints': '5k 标注', 'tags': ['基线对比'], 'created_by': 'alice',
        })
        run_b = self.tools.call('start_run', {
            'request_id': 'cmp-b', 'key': self.loop_key, 'title': '主动学习 + 蒸馏',
            'objective': '教师模型蒸馏', 'constraints': '5k 标注', 'tags': ['基线对比'], 'created_by': 'bob',
        })

        # Timeline A: two rounds of experiment_result metrics + decision
        self._add_state(run_a['timeline_id'], 'experiment_result', 'e1', {
            'action_id': 'round-1', 'metrics': {'f1': 0.81, 'fpr': 0.045}, 'result_ref': 's3://models/a-r1',
        }, run_id=run_a['run_id'], task_id='t1', at=101.0)
        self._add_state(run_a['timeline_id'], 'experiment_result', 'e2', {
            'action_id': 'round-2', 'metrics': {'f1': 0.79, 'fpr': 0.06}, 'result_ref': 's3://models/a-r2',
        }, run_id=run_a['run_id'], task_id='t2', at=102.0)
        self._add_state(run_a['timeline_id'], 'judgment', 'j1', {
            'effect': 'resolve', 'conclusion': '阈值过低引入伪标签噪声，第 2 轮回落',
        }, at=103.0)
        self.tools.call('append_timeline', {
            'timeline_id': run_a['timeline_id'], 'key': 'dec-a', 'kind': 'decision',
            'text': '放弃低阈值伪标签，保留第 1 轮权重',
        })

        # Timeline B: higher F1, lower FPR, plus flat numeric summary_only metric
        self._add_state(run_b['timeline_id'], 'experiment_result', 'e1', {
            'action_id': 'distill-1', 'metrics': {'f1': 0.86, 'fpr': 0.03}, 'result_ref': 's3://models/b-r1',
        }, run_id=run_b['run_id'], task_id='tb1', at=101.0)
        self._add_state(run_b['timeline_id'], 'experiment_result', 'e2', {
            'action_id': 'distill-2', 'metrics': {'f1': 0.91, 'fpr': 0.021}, 'result_ref': 's3://models/b-r2',
        }, run_id=run_b['run_id'], task_id='tb2', at=102.0)
        self._add_state(run_b['timeline_id'], 'summary_only', 's1', {'score': 95.5, 'priority': 1}, at=103.0)

        # Also add an active observation view on Timeline B to verify observation extraction
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                "INSERT INTO observations VALUES (?,?,?,?,?,?,?)",
                (run_b['run_id'], 'eval-curve', run_b['timeline_id'], 'g1', '{}', 0, None),
            )
            db.execute(
                "INSERT INTO observation_views VALUES (?,?,?,?,?)",
                (run_b['run_id'], 'eval-curve', run_b['timeline_id'], 1,
                 '{"at":100,"view":{"summary":"PR-AUC 0.93","series":[{"label":"pr_auc","points":[[1,0.88],[2,0.93]]}]}}'),
            )
            db.commit()

        # Also write matching metrics into work_results on Timeline A to verify state metrics are NOT duplicated
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(
                "INSERT INTO work_results VALUES (?,?,?,?)",
                (run_a['timeline_id'], 'r-dup-1', 1,
                 '{"id":"r-dup-1","revision":1,"at":101,"value":{"metrics":{"f1":0.81,"result_only_metric":0.77}}}'),
            )
            db.commit()

        # Compare by tag
        compared = self.tools.call('compare_timelines', {'tag': '基线对比'})
        self.assertEqual(len(compared['timelines']), 2)
        # Shared metrics ('f1', 'fpr') appear before single-timeline metrics
        self.assertEqual(compared['metric_keys'][:2], ['f1', 'fpr'])
        self.assertIn('pr_auc', compared['metric_keys'])
        self.assertIn('score', compared['metric_keys'])
        self.assertNotIn('priority', compared['metric_keys'])

        by_id = {t['timeline_id']: t for t in compared['timelines']}
        a = by_id[run_a['timeline_id']]
        b = by_id[run_b['timeline_id']]
        self.assertEqual(a['metrics']['f1']['count'], 2)
        self.assertEqual(a['metrics']['result_only_metric']['source'], 'result')
        self.assertEqual(a['metrics']['result_only_metric']['latest'], 0.77)
        self.assertEqual(a['metrics']['f1']['max']['value'], 0.81)
        self.assertEqual(a['metrics']['f1']['max']['label'], 'round-1')
        self.assertEqual(a['metrics']['f1']['latest'], 0.79)
        self.assertEqual(b['metrics']['f1']['max']['value'], 0.91)
        self.assertEqual(b['metrics']['fpr']['min']['value'], 0.021)
        self.assertEqual(b['metrics']['pr_auc']['source'], 'observation')
        self.assertEqual(b['metrics']['pr_auc']['max']['value'], 0.93)
        self.assertTrue(any('放弃低阈值伪标签' in d['text'] for d in a['decisions']))
        self.assertTrue(any(art['ref'] == 's3://models/b-r2' for art in b['artifacts']))

        # Compare by run_ids resolves and deduplicates to Timelines
        by_runs = self.tools.call('compare_timelines', {'run_ids': [run_a['run_id'], run_b['run_id'], run_a['run_id']]})
        self.assertEqual(by_runs['scope']['timeline_ids'], [run_a['timeline_id'], run_b['timeline_id']])

    def test_search_timelines_returns_compact_history_for_agents(self):
        run_a = self.tools.call('start_run', {
            'request_id': 'srch-a', 'key': self.loop_key, 'title': '方案 A',
            'objective': '难例挖掘提升召回', 'tags': ['消融实验'],
        })
        self._add_state(run_a['timeline_id'], 'experiment_result', 'e1', {
            'action_id': 'a1', 'metrics': {'f1': 0.88},
        })
        self.tools.call('append_timeline', {
            'timeline_id': run_a['timeline_id'], 'key': 'd1', 'kind': 'decision',
            'text': '难例采样比例 30% 最稳定',
        })
        other = self.tools.call('manage_timeline', {'action': 'create', 'title': 'Round 300 baseline', 'objective': '无关内容', 'tags': ['其他']})['timeline']

        found = self.tools.call('list_timelines', {'view': 'search', 'query': '30%', 'tag': '消融实验'})
        self.assertEqual(found['total'], 1)
        # Ensure '%' is literal (does not match 'Round 300 baseline') and JSON envelope keys like 'revision' do not false-match
        self.assertEqual(self.tools.call('list_timelines', {'view': 'search', 'query': '30%'})['total'], 1)
        self.assertEqual(self.tools.call('list_timelines', {'view': 'search', 'query': 'revision'})['total'], 0)
        item = found['timelines'][0]
        self.assertEqual(item['timeline_id'], run_a['timeline_id'])
        self.assertEqual(item['metrics']['f1'], {'latest': 0.88, 'max': 0.88, 'min': 0.88, 'count': 1})
        self.assertNotIn('points', item['metrics']['f1'])
        self.assertEqual(item['decisions'][0]['text'], '难例采样比例 30% 最稳定')

        by_status = self.tools.call('list_timelines', {'status': 'running'})
        self.assertEqual([t['timeline_id'] for t in by_status['timelines']], [run_a['timeline_id']])
        self.assertNotIn(other['id'], [t['timeline_id'] for t in by_status['timelines']])

    def test_thin_launcher_skill_guides_history_recall_tags_and_web_links(self):
        from loop_anything.packaging.skill_bundle import render_loop_launcher
        loop = self.tools.call('read_loop', {'key': self.loop_key})['loop']
        text = render_loop_launcher(loop, platform_url='http://team.example')
        self.assertIn('list_timelines', text)
        self.assertIn('compare_timelines', text)
        self.assertIn('tags', text)
        self.assertIn('web_url', text)
        self.assertIn('compare_url', text)

    def test_compare_rejects_mixed_selectors_and_search_handles_continued_and_non_string_progress(self):
        run_a = self.tools.call('start_run', {
            'request_id': 'cont-a', 'key': self.loop_key, 'title': 'Continued Study', 'tags': ['exp-cont'],
        })
        # P2-7: combining explicit timeline_ids/run_ids with tag or loop_id must raise Invalid
        with self.assertRaises(Invalid):
            self.tools.call('compare_timelines', {'timeline_ids': [run_a['timeline_id']], 'tag': 'exp-cont'})
        with self.assertRaises(Invalid):
            self.tools.call('compare_timelines', {'run_ids': [run_a['run_id']], 'loop_id': 'iter-opt'})

        # P2-8: non-string progress must not crash compare_timelines or list_timelines
        with self.store.edit(run_a['run_id']) as run:
            run['progress'] = {'step': 2}
        compared = self.tools.call('compare_timelines', {'timeline_ids': [run_a['timeline_id']]})
        self.assertEqual(len(compared['timelines']), 1)

        # P1-11: status='continued' finds Timelines that have a continued Run even when active_run is newer
        with self.store.edit(run_a['run_id']) as run:
            run['status'] = 'paused'
        self.tools.call('start_run', {
            'request_id': 'cont-b', 'key': self.loop_key, 'title': 'Continued Study v2',
            'continue_run_id': run_a['run_id'],
        })
        cont_list = self.tools.call('list_timelines', {'status': 'continued'})
        self.assertEqual([t['timeline_id'] for t in cont_list['timelines']], [run_a['timeline_id']])

    def test_compare_merges_cross_run_observations_without_losing_historical_best(self):
        run_1 = self.tools.call('start_run', {
            'request_id': 'obs-r1', 'key': self.loop_key, 'title': 'Multi-Run Obs', 'tags': ['obs-merge'],
        })
        with self.store.edit(run_1['run_id']) as r:
            r['status'] = 'paused'
        run_2 = self.tools.call('start_run', {
            'request_id': 'obs-r2', 'key': self.loop_key, 'title': 'Multi-Run Obs v2',
            'continue_run_id': run_1['run_id'],
        })
        tl_id = run_1['timeline_id']
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            # Separate per-Run observations with same name 'eval-curve' and label 'f1': Run 1 = 0.95 at step 200, Run 2 = 0.72 at step 200
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", (run_1['run_id'], 'eval-curve', tl_id, 'g1', '{}', 0, None))
            db.execute("INSERT INTO observation_views VALUES (?,?,?,?,?)", (
                run_1['run_id'], 'eval-curve', tl_id, 1,
                '{"at":100,"view":{"series":[{"label":"f1","points":[[100,0.80],[200,0.95]]},{"label":"superset","points":[[1,0.95]]},{"label":"window","points":[[100,0.70],[200,0.82]]}]}}',
            ))
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", (run_2['run_id'], 'eval-curve', tl_id, 'g2', '{}', 0, None))
            db.execute("INSERT INTO observation_views VALUES (?,?,?,?,?)", (
                run_2['run_id'], 'eval-curve', tl_id, 1,
                '{"at":200,"view":{"series":[{"label":"f1","points":[[100,0.60],[200,0.72]]},{"label":"superset","points":[[1,0.95],[2,0.72]]},{"label":"window","points":[[200,0.82],[300,0.91]]}]}}',
            ))
            db.commit()

        compared = self.tools.call('compare_timelines', {'timeline_ids': [tl_id]})
        metrics = compared['timelines'][0]['metrics']
        self.assertEqual(metrics['f1']['max']['value'], 0.95)
        self.assertEqual(metrics['f1']['max']['run_id'], run_1['run_id'])
        self.assertEqual(metrics['f1']['min']['value'], 0.60)
        self.assertEqual(metrics['f1']['latest'], 0.72)
        self.assertEqual(metrics['f1']['count'], 4)
        # Stride is preserved (100, 200, 300, 400 rather than 100, 200, 201, 202) and original step labels are kept
        self.assertEqual([pt[0] for pt in metrics['f1']['points']], [100, 200, 300, 400])
        self.assertEqual(metrics['f1']['points'][2][2], 'step 100')
        self.assertEqual(metrics['f1']['points'][3][2], 'step 200')
        # Full-timeline superset should not duplicate point 1 AND must preserve Run 1 provenance on point 1
        self.assertEqual(metrics['superset']['count'], 2)
        self.assertEqual(metrics['superset']['max']['value'], 0.95)
        self.assertEqual(metrics['superset']['max']['run_id'], run_1['run_id'])
        # Partially overlapping sliding window [100, 200] + [200, 300] merges cleanly to [100, 200, 300]
        self.assertEqual(metrics['window']['count'], 3)
        self.assertEqual([pt[0] for pt in metrics['window']['points']], [100, 200, 300])
        self.assertEqual(metrics['window']['max']['value'], 0.91)
        self.assertEqual(metrics['window']['max']['x'], 300)
        self.assertEqual(metrics['window']['max']['run_id'], run_2['run_id'])


if __name__ == '__main__':
    unittest.main()
