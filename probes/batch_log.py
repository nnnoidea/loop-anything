#!/usr/bin/env python3
"""Built-in pluggable probe for data pipelines and batch processing jobs (progress.json)."""
import json
from pathlib import Path
import sys


def inspect(root: Path) -> dict:
    for fname in ('progress.json', 'batch_status.json'):
        f = root / fname
        if f.is_file():
            data = json.loads(f.read_text(encoding='utf-8'))
            mtime = f.stat().st_mtime
            done = int(data.get('processed') or data.get('completed') or 0)
            total = int(data.get('total') or 0)
            failed = int(data.get('failed') or 0)
            pct = round(done / total * 100.0, 1) if total > 0 else 0.0
            status = str(data.get('status') or ('failed' if failed > 0 and done < total else ('completed' if total > 0 and done >= total else 'running')))
            incidents = []
            if failed > 0:
                err_msg = str(data.get('last_error') or f'{failed} batch items failed')[:240]
                incidents.append({'key': 'batch-failures', 'kind': 'fault', 'summary': err_msg})
            rounds = []
            for idx, pt in enumerate(data.get('checkpoints') or []):
                if isinstance(pt, dict) and isinstance(pt.get('processed'), (int, float)):
                    rounds.append({
                        'id': str(pt.get('id') or f'batch-{idx + 1}'),
                        'label': str(pt.get('label') or f'Batch {idx + 1}'),
                        'status': str(pt.get('status') or 'completed'),
                        'metric': float(pt['processed']),
                        'updated_at': float(pt.get('updated_at') or mtime),
                    })
            return {
                'schema_version': 1,
                'title': str(data.get('title') or root.name),
                'status': status,
                'headline': f'{done}/{total} processed ({pct}%)' if total else f'{done} items processed',
                'primary_metric': {'name': 'completion_pct', 'value': pct, 'higher_is_better': True} if total else {'name': 'processed', 'value': float(done), 'higher_is_better': True},
                'rounds': rounds,
                'incidents': incidents,
                'deliverables': [{'label': 'Output', 'path': str(data['output_path'])}] if data.get('output_path') else [],
                'updated_at': mtime,
            }
    return {'schema_version': 1, 'status': 'pending', 'headline': 'No batch progress file found'}


def main():
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    print(json.dumps(inspect(target), ensure_ascii=False))


if __name__ == '__main__':
    main()
