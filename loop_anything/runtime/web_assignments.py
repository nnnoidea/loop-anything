"""Loop reviews launched from the web workspace. Results persist on a Timeline."""
import json
import time
from urllib.parse import urlencode

from loop_anything.paths import platform_skill_directory
from loop_anything.runtime import agent_models, timelines, work
from loop_anything.runtime.agent_models import MODEL_NAME
from loop_anything.runtime.model import Conflict, Invalid, digest
from loop_anything.runtime.store import uid

REVIEW_COLUMNS = """e.timeline_id,e.key,json_extract(e.document,'$.review.run_count') AS count,
    json_extract(e.document,'$.at') AS at,
    EXISTS(SELECT 1 FROM work_review_html h WHERE h.timeline_id=e.timeline_id AND h.key=e.key) AS has_html"""
REVIEW_ENTRY = """json_type(e.document,'$.review.loop_id')='text'
    AND json_extract(e.document,'$.source_timeline_id')=e.timeline_id"""


def latest_reports(db, loop_id=None):
    where = " AND json_extract(e.document,'$.review.loop_id')=?" if loop_id else ""
    return db.execute(f"""WITH ranked AS (
        SELECT {REVIEW_COLUMNS},json_extract(e.document,'$.review.loop_id') AS loop_id,
               row_number() OVER(PARTITION BY json_extract(e.document,'$.review.loop_id')
                                 ORDER BY json_extract(e.document,'$.at') DESC,e.rowid DESC) AS rank
        FROM work_entries e WHERE {REVIEW_ENTRY}{where})
        SELECT * FROM ranked WHERE rank=1""", (loop_id,) if loop_id else ())


def review_entry(db, session):
    assignment = session['assignment']
    return db.execute(f"""SELECT {REVIEW_COLUMNS} FROM work_entries e WHERE e.timeline_id=? AND e.key=?
                      AND json_extract(e.document,'$.review.loop_id')=? AND {REVIEW_ENTRY}""",
                      (assignment['timeline_id'], session['id'] + ':report', assignment['scope']['loop_id'])).fetchone()


def report_url(timeline_id, key):
    return '/api/assignments/review/report?' + urlencode(dict(timeline_id=timeline_id, key=key))


def report_metadata(report):
    return dict(reported_at=report['at'], count=report['count'],
                report_url=report_url(report['timeline_id'], report['key']) if report['has_html'] else None)


def save_report_html(db, entry, html):
    if not entry.get('review') or not entry['text'].strip():
        raise Invalid('HTML 报告需要回顾记录与供 Agent 接续的正文')
    content = html.encode('utf-8')
    if len(content) > 1024 * 1024:
        raise Invalid('回顾 HTML 须在 1 MiB 以内')
    identity = (entry['source_timeline_id'], entry['key'])
    db.execute("""INSERT INTO work_review_html(timeline_id,key,html) VALUES (?,?,?)
        ON CONFLICT(timeline_id,key) DO UPDATE SET html=excluded.html""", (*identity, content))
    return report_url(*identity)


def read_report_html(store, timeline_id, key):
    with store.connection() as db:
        row = db.execute('SELECT html FROM work_review_html WHERE timeline_id=? AND key=?', (timeline_id, key)).fetchone()
    if row is None:
        raise Invalid('没有找到这份 HTML 报告')
    return row[0]


def start(store, args):
    kind = args.get('kind') or 'review'
    if kind != 'review':
        raise Invalid('仅支持发起 Loop 运行复盘')
    if 'model' in args:
        raw_model = args['model']
        model = raw_model.strip() if isinstance(raw_model, str) else raw_model
    else:
        model = agent_models.DEFAULT_MODEL
    request = args.get('request_id')
    if not isinstance(request, str) or not request.strip():
        raise Invalid('请提供请求标识')
    if model is not None and (not isinstance(model, str) or not MODEL_NAME.fullmatch(model)):
        raise Invalid('请填写模型名称')
    ident = 'session-' + digest(['web', request])[:24]
    with work.transaction(store) as db:
        old = db.execute("SELECT document FROM work_objects WHERE kind='session' AND id=?", (ident,)).fetchone()
        if old:
            session = json.loads(old[0])
            if session['assignment']['request'] != args:
                raise Conflict('请求内容已改变')
            return {'id': ident, 'timeline_id': session['assignment']['timeline_id']}
        key = args.get('loop_key')
        row = db.execute("SELECT document FROM loop_definitions WHERE key=?", (key,)).fetchone()
        if row is None:
            raise Invalid('请选择要复盘的 Loop')
        loop = json.loads(row[0])
        scope = {'loop_id': loop['id'], 'created_to': args['created_to'], 'archived': 'include'}
        if args.get('this_version', True):
            scope['loop_key'] = key
        if 'created_from' in args:
            scope['created_from'] = args['created_from']
        from loop_anything.runtime.run_library import list_runs
        sample = list_runs(store, **scope, view='revisions', limit=1)
        if not sample['total']:
            raise Invalid('所选范围内还没有 Run')
        title = loop.get('name') or loop['id']
        prior = db.execute("""SELECT json_extract(document,'$.assignment.timeline_id') FROM work_objects
            WHERE kind='session' AND json_extract(document,'$.assignment.kind')='review'
            AND json_extract(document,'$.assignment.scope.loop_id')=? LIMIT 1""", (loop['id'],)).fetchone()
        report = latest_reports(db, loop['id']).fetchone()
        timeline = report['timeline_id'] if report else (prior[0] if prior else None)
        if timeline is None:
            objective = '持续复盘并优化 ' + title
            timeline = timelines.create(db, objective=objective, title=objective)['id']
        assignment = dict(kind='review', title=title, timeline_id=timeline, model=model, scope=scope, request=args, count=sample['total'])
        work.put(db, 'session', dict(id=ident, token=uid('session-token'), state='queued', process_id=None, wake=None,
                                     created_at=time.time(), assignment=assignment, native_session=None))
    return {'id': ident, 'timeline_id': timeline}


def overview(store, kind='review'):
    if kind != 'review':
        raise Invalid('未知页面')
    with store.connection() as db:
        db.execute('BEGIN')
        items = []
        for row in db.execute("""SELECT id,json_extract(document,'$.assignment') AS assignment,
                json_extract(document,'$.state') AS state,json_extract(document,'$.created_at') AS at,
                json_extract(document,'$.error') AS error,json_extract(document,'$.process_id') AS pid,
                json_extract(document,'$.wake') AS wake FROM work_objects WHERE kind='session'
                AND json_extract(document,'$.assignment.kind')='review' ORDER BY json_extract(document,'$.created_at') DESC"""):
            a = json.loads(row['assignment'])
            alive = work.alive(row['pid'])
            items.append(dict(
                id=row['id'], title=a['title'], timeline_id=a['timeline_id'], model=a['model'],
                state=row['state'], at=row['at'], error=row['error'],
                count=a.get('count'), scope=a['scope'],
                can_recover=row['state'] == 'unknown' and not alive,
            ))
        web_items = {(item['timeline_id'], item['id'] + ':report'): item for item in items}
        for report in latest_reports(db):
            lid = report['loop_id']
            item = web_items.get((report['timeline_id'], report['key']))
            if item and item['scope']['loop_id'] == lid:
                item.update(report_metadata(report))
                continue
            loop = db.execute("SELECT json_extract(document,'$.name') FROM loop_definitions WHERE json_extract(document,'$.id')=? LIMIT 1", (lid,)).fetchone()
            items.append(dict(id=None, title=(loop[0] if loop else None) or lid, timeline_id=report['timeline_id'],
                              state='completed', at=report['at'], scope={'loop_id': lid}, **report_metadata(report)))
        items.sort(key=lambda item: item['at'], reverse=True)
        return {'items': items}


def follow_up(store, ident, args, *, instruction=False):
    message = args.get('text', '')
    if not isinstance(message, str):
        raise Invalid('请填写补充说明')
    message = message.strip()
    with work.transaction(store) as db:
        session = work.get(db, 'session', ident)
        if 'assignment' not in session or session['assignment'].get('kind') != 'review':
            raise Conflict('该会话不是 Loop 运行复盘')
        state = session['state']
        work.retry_session(session, args.get('confirmed_stopped') is True, follow_up=False)
        if state != 'unknown' and not message:
            raise Invalid('请填写补充说明')
        timeline_id = session['assignment']['timeline_id']
        if message:
            entry = timelines.append(db, timeline_id, uid('reply'), message, 'decision', actor='user')
            session['reply_sequence'] = entry['sequence']
        session['reply'] = message or '原进程已确认停止。请核对已有进度后接着完成复盘报告。'
        work.put(db, 'session', session)
    return {'id': ident}


def launch(store, session, context):
    a = session['assignment']
    directory = platform_skill_directory()
    context.update(timeline_id=a['timeline_id'], scope=a['scope'])
    if a['scope']:
        context.update({k: a['scope'][k] for k in ('loop_id', 'loop_key') if k in a['scope']})
    context['assignment'] = {
        'kind': 'review', 'reply': session.get('reply'), 'objective': a['title'],
        'report_key': session['id'] + ':report',
        'review': {'loop_id': a['scope']['loop_id'], 'run_count': a['count']},
    }
    base = ['codex', 'exec']
    native = session.get('native_session')
    if native:
        base += ['resume']
    model_args = ['--model', a['model']] if a.get('model') else []
    command = base + ['--skip-git-repo-check', '--json'] + model_args + ([native['id']] if native else []) + ['-']
    config = dict(kind='agent', command=command, agent_cli='codex')
    if native:
        config['cwd'] = native.get('cwd')
    opening = 'Act on the latest user instruction in assignment.reply.' if session.get('reply') else 'Carry out the Loop review in assignment.objective.'
    from loop_anything.interfaces.platform_tools import PlatformTools
    from loop_anything.runtime.agent_prompt import tool_context
    from loop_anything.capabilities import CAPABILITIES
    detailed = set(CAPABILITIES['run_facts'][1]) | {'read_timeline'}
    instructions = (directory / 'references/loop-review.md').read_text(encoding='utf-8')
    context.update(tool_context(PlatformTools(store).definitions(), {}, detailed))
    payload = {'assignment': context['assignment'], **context,
               'instructions': instructions + ' Use python3 PLATFORM_CLIENT TOOL --arguments JSON with platform_client. '
                               'Write in the user’s language and keep credentials out of reports.'}
    return config, opening + '\n' + json.dumps(payload, ensure_ascii=False)


def finished(db, session):
    report = review_entry(db, session)
    if report and report['has_html']:
        return 'completed', None
    return 'failed', ('Agent 已保存复盘记录，尚未提交 ReadableDocs HTML。' if report
                      else 'Agent 已退出，尚未提交复盘记录和 HTML 报告。')
