"""Send a platform notification to an explicit existing cc-connect chat."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def definitely_not_sent(error):
    """Known CLI connection failures and explicit rejections, never generic failures."""
    return bool(re.fullmatch(r'Error: cc-connect is not running \(socket not found: [^\n]+\)', error) or
                re.fullmatch(r'Error: failed to connect: Post "http://unix/send": dial unix [^\n]+: connect: (?:no such file or directory|connection refused|permission denied)', error) or
                re.fullmatch(r'Error: project "[^\n]+" not found', error) or
                # Feishu 230002: the bot is outside the chat; the API rejected delivery.
                re.fullmatch(r'Error: (?:feishu|lark): (?:reply|send) failed code=230002 msg=[^\n]*', error))


def sender_command(executable=None, data_dir=None):
    project, session = (os.environ.get(key, '').strip() for key in ('CC_PROJECT', 'CC_SESSION_KEY'))
    if not project or not session:
        raise ValueError('CC_PROJECT and CC_SESSION_KEY are required; configure notifications from the intended cc-connect chat')
    executable = shutil.which(executable or 'cc-connect')
    if not executable:
        raise ValueError('cc-connect is not installed; use the existing bridge setup first')
    directory = data_dir or os.environ.get('CC_DATA_DIR', '').strip()
    command = [sys.executable, str(Path(__file__).resolve()), '--project', project, '--session', session,
               '--executable', str(Path(executable).absolute())]
    if directory:command += ['--data-dir', str(Path(directory).expanduser().resolve())]
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--print-command', action='store_true', help='Print sender argv for the current cc-connect chat without sending a message')
    for name in ('project', 'session', 'data-dir'):
        parser.add_argument('--' + name)
    parser.add_argument('--executable', default='cc-connect')
    args = parser.parse_args()
    if args.print_command:
        try:
            print(json.dumps(sender_command(args.executable,args.data_dir), ensure_ascii=False))
        except ValueError as exc:
            parser.error(str(exc))
        return
    send_attempted=False
    checked=None
    try:
        notice = json.load(sys.stdin)
        if not isinstance(notice, dict):
            raise ValueError('Notification payload must be a JSON object')
        notice_id = str(notice.get('id') or notice.get('notification_id') or '')
        outlet = notice.get('outlet') if isinstance(notice.get('outlet'), dict) else {}
        project = outlet.get('identity') or notice.get('identity') or args.project
        if 'destination' in outlet:
            session = outlet.get('destination') or args.session
        else:
            session = notice.get('destination') or args.session
        conversation = notice.get('conversation')
        if isinstance(conversation, dict) and conversation.get('session_key'):
            session = conversation['session_key']
        directory = args.data_dir
        if not isinstance(project, str) or not project.strip():
            raise ValueError('The project/identity must be explicit')
        if not isinstance(session, str) or not session.strip():
            raise ValueError('Empty destination session; bind a Feishu conversation before sending')
        executable = args.executable
        from cc_connect_context import prepare_delivery
        prepared = prepare_delivery(session, conversation if isinstance(conversation, dict) else None)
        session, checked = prepared['session'], prepared['conversation']
        body_text = str(notice.get('message') or '').strip()
        if not body_text:
            raise ValueError('Notification message must be nonempty')
        lockscreen_mode = bool(notice.get('lockscreen_text')) or notice.get('format') == 'lockscreen'
        if lockscreen_mode:
            lines = [ln for ln in body_text.splitlines() if ln.strip()]
            has_url = ('http://' in body_text or 'https://' in body_text
                       or '/#work/' in body_text or '/#run/' in body_text)
            if notice.get('web_url') and not has_url:
                link_line = '直达看板：' + str(notice['web_url'])
                if lines and lines[-1].lstrip().startswith('💬'):
                    lines.insert(len(lines) - 1, link_line)
                else:
                    lines.append(link_line)
        else:
            title = str(notice.get('title') or '任务通知')
            lines = [title, body_text]
            if notice.get('task_label') and not notice.get('request_id'):
                labels = {'completed': '已完成', 'executing': '执行中', 'fault': '失败', 'ready': '就绪', 'held': '等待放行', 'waiting_user': '等你处理'}
                lines.append('当前节点：' + notice['task_label'] + '（' + labels.get(notice.get('task_status'), notice.get('task_status', '')) + '）')
            if notice.get('reason'):
                lines.append(str(notice['reason']))
            if notice.get('reply'):
                if notice.get('web_url'):
                    lines.append('需要你确认：可直接回复本对话，或打开下方链接在网页中处理。')
                else:
                    lines.append('需要你确认：请直接回复本对话。')
            if notice.get('web_url') and str(notice['web_url']) not in body_text:
                lines.append('查看进展：' + str(notice['web_url']))
            if notice.get('compare_url') and str(notice['compare_url']) not in body_text:
                lines.append('专题对比：' + str(notice['compare_url']))
            if notice.get('reply'):
                refs = []
                if notice.get('run_id'):
                    refs.append(f"run_id={notice['run_id']}")
                if notice_id:
                    refs.append(f"id={notice_id}")
                if refs:
                    lines.append('回复索引：' + ' · '.join(refs))
            if notice.get('request_id') and str(notice['request_id']) not in body_text:
                lines.append('请求：' + str(notice['request_id']))
        send_attempted=True
        try:
            result = subprocess.run([executable, 'send', '--project', project, '--session', session,
                                     *(['--data-dir', directory] if directory else []), '--stdin'], input='\n'.join(lines), text=True,
                                    encoding='utf-8', capture_output=True, timeout=25)
        except (FileNotFoundError, PermissionError):
            send_attempted=False
            raise
        if result.returncode:
            error=result.stderr.strip()
            if definitely_not_sent(error):send_attempted=False
            raise ValueError('cc-connect send failed: ' + (error or str(result.returncode)))
        print(json.dumps({'delivered': True, 'channel': 'cc-connect', 'reference': notice_id, 'delivery_session_key':session, **({'conversation':checked} if checked else {})}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({'delivered': False, 'not_sent':not send_attempted, 'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(2)


if __name__ == '__main__':
    main()
