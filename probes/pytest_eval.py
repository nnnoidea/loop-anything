#!/usr/bin/env python3
"""Built-in pluggable probe for non-training evaluation & regression test suites.

Detects `pytest_report.json` or `eval_summary.json` and emits canonical `topic_probe` v1 JSON.
"""
import json
from pathlib import Path
import sys


def inspect(root: Path) -> dict:
    for fname in ('eval_summary.json', 'pytest_report.json'):
        f = root / fname
        if f.is_file():
            data = json.loads(f.read_text(encoding='utf-8'))
            mtime = f.stat().st_mtime
            summary = data.get('summary') if isinstance(data.get('summary'), dict) else data
            passed = int(summary.get('passed') or 0)
            failed = int(summary.get('failed') or 0)
            errors = int(summary.get('errors') or summary.get('error') or 0)
            total = int(summary.get('total') or (passed + failed + errors))
            pass_rate = round((passed / total) * 100.0, 2) if total > 0 else 0.0
            status = 'failed' if (failed + errors) > 0 else ('completed' if total > 0 else 'pending')

            incidents = []
            for item in (data.get('failures') or data.get('tests') or []):
                if isinstance(item, dict) and item.get('outcome', 'failed') in ('failed', 'error'):
                    nodeid = str(item.get('nodeid') or item.get('name') or 'case')
                    msg = str(item.get('message') or item.get('longrepr') or 'Regression failure')[:240]
                    incidents.append({'key': f'fail:{nodeid}', 'kind': 'fault', 'summary': f'{nodeid}: {msg}'})
            if (failed + errors) > 0 and not incidents:
                incidents.append({'key': 'suite-failed', 'kind': 'fault', 'summary': f'{failed} failed, {errors} errors out of {total} cases'})

            rounds = []
            for idx, hist in enumerate(data.get('history') or []):
                if isinstance(hist, dict) and isinstance(hist.get('pass_rate'), (int, float)):
                    rounds.append({
                        'id': str(hist.get('id') or f'run-{idx + 1}'),
                        'label': str(hist.get('label') or f'Run {idx + 1}'),
                        'status': str(hist.get('status') or 'completed'),
                        'metric': float(hist['pass_rate']),
                        'updated_at': float(hist.get('updated_at') or mtime),
                    })
            if not rounds and total > 0:
                rounds.append({'id': 'latest', 'label': 'Latest suite', 'status': status, 'metric': pass_rate, 'updated_at': mtime})

            events = []
            baseline = summary.get('baseline_pass_rate')
            if isinstance(baseline, (int, float)) and pass_rate > float(baseline):
                events.append({
                    'kind': 'highlight',
                    'dedupe_key': f'pass-rate:{pass_rate}',
                    'message': f'Pass rate improved to {pass_rate}% (baseline {baseline}%)',
                })

            return {
                'schema_version': 1,
                'title': str(data.get('title') or root.name),
                'status': status,
                'headline': f'{passed}/{total} passed ({pass_rate}%)' + (f' · {failed + errors} failed' if failed + errors else ''),
                'primary_metric': {'name': 'pass_rate', 'value': pass_rate, 'higher_is_better': True},
                'rounds': rounds,
                'incidents': incidents[:10],
                'events': events,
                'updated_at': mtime,
            }
    return {'schema_version': 1, 'status': 'pending', 'headline': 'No evaluation report found'}


def main():
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    print(json.dumps(inspect(target), ensure_ascii=False))


if __name__ == '__main__':
    main()
