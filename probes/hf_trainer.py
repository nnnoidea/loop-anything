#!/usr/bin/env python3
"""Built-in pluggable probe for HuggingFace / Trainer-style directories (trainer_state.json).

Executes under the exact same read-only `topic_probe` v1 contract as user-authored probes.
"""
import json
from pathlib import Path
import sys


def inspect(root: Path) -> dict:
    state_file = root / 'trainer_state.json'
    if not state_file.is_file():
        ckpts = sorted(root.glob('checkpoint-*/trainer_state.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        if not ckpts:
            return {'schema_version': 1, 'status': 'pending', 'headline': 'Waiting for trainer_state.json'}
        state_file = ckpts[0]
    data = json.loads(state_file.read_text(encoding='utf-8'))
    log_history = data.get('log_history') if isinstance(data.get('log_history'), list) else []
    max_steps = data.get('max_steps') or 0
    global_step = data.get('global_step') or 0
    mtime = state_file.stat().st_mtime

    eval_points = []
    train_points = []
    for entry in log_history:
        if not isinstance(entry, dict):
            continue
        step = entry.get('step')
        if not isinstance(step, (int, float)):
            continue
        for k, v in entry.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if k.startswith('eval_') and k not in ('eval_runtime', 'eval_samples_per_second', 'eval_steps_per_second'):
                    eval_points.append((step, k, float(v)))
                elif k == 'loss':
                    train_points.append((step, 'loss', float(v)))

    primary_metric = None
    rounds = []
    events = []
    if eval_points:
        # Pick the primary eval metric (prefer accuracy/f1/score over eval_loss)
        metric_names = list(dict.fromkeys(k for _, k, _ in eval_points))
        chosen = next((m for m in metric_names if not m.endswith('loss')), metric_names[0])
        higher = not any(tok in chosen.lower() for tok in ('loss', 'error', 'wer', 'cer', 'perplexity'))
        series = [(s, v) for s, k, v in eval_points if k == chosen]
        best_step, best_val = (max(series, key=lambda p: p[1]) if higher else min(series, key=lambda p: p[1]))
        primary_metric = {'name': chosen, 'value': round(best_val, 6), 'higher_is_better': higher}
        for s, v in series[-30:]:
            rounds.append({'id': f'step-{int(s)}', 'label': f'step {int(s)}', 'status': 'completed', 'metric': round(v, 6), 'updated_at': mtime})
        if len(series) >= 2 and series[-1][0] == best_step:
            prev_best = (max(v for _, v in series[:-1]) if higher else min(v for _, v in series[:-1]))
            if (higher and best_val > prev_best) or (not higher and best_val < prev_best):
                events.append({
                    'kind': 'highlight',
                    'dedupe_key': f'best:{chosen}:{int(best_step)}',
                    'message': f'New best {chosen}: {best_val:.4f} at step {int(best_step)} (prev {prev_best:.4f})',
                })
    elif train_points:
        best_step, best_val = min(train_points, key=lambda p: p[1])
        primary_metric = {'name': 'loss', 'value': round(best_val, 6), 'higher_is_better': False}
        for s, v in train_points[-30:]:
            rounds.append({'id': f'step-{int(s)}', 'label': f'step {int(s)}', 'status': 'completed', 'metric': round(v, 6), 'updated_at': mtime})

    done = bool(max_steps and global_step >= max_steps)
    status = 'completed' if done else 'running'
    pct = f' ({round(global_step / max_steps * 100)}%)' if max_steps else ''
    headline = f'Step {global_step}/{max_steps}{pct}' if max_steps else f'Step {global_step}'
    if primary_metric:
        headline += f" · {primary_metric['name']}={primary_metric['value']}"

    deliverables = []
    best_ckpt = data.get('best_model_checkpoint')
    if isinstance(best_ckpt, str) and best_ckpt:
        deliverables.append({'label': 'Best checkpoint', 'path': best_ckpt})

    resume_cmd = None
    for name in ('train.sh', 'run.sh', 'train.py'):
        if (root / name).is_file():
            resume_cmd = (['bash', name, '--resume'] if name.endswith('.sh') else ['python3', name, '--resume_from_checkpoint', 'auto'])
            break

    return {
        'schema_version': 1,
        'title': root.name,
        'status': status,
        'headline': headline,
        'primary_metric': primary_metric,
        'rounds': rounds,
        'deliverables': deliverables,
        'events': events,
        'updated_at': mtime,
        **({'resume_command': resume_cmd} if resume_cmd else {}),
    }


def main():
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    print(json.dumps(inspect(target), ensure_ascii=False))


if __name__ == '__main__':
    main()
