"""Manual diagnostic reports. Only start()/retry from the UI can send a report."""
import hashlib
import json
from pathlib import Path
import platform
import socket
import ssl
import threading
import time
import uuid
from contextlib import contextmanager

from . import cloud_diagnostics as D
from .request_trace import safe

_lock = threading.Lock()
_busy = set()
_checking = threading.Lock()
_network_errors = {'timeout': TimeoutError, 'dns': socket.gaierror, 'tls': ssl.SSLError,
                   'certificate': ssl.SSLCertVerificationError, 'tls_eof': ssl.SSLEOFError}


@contextmanager
def connect(directory):
    db = D.connect(directory)
    try:
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS manual_reports '
                       '(id TEXT PRIMARY KEY, owner TEXT, at INTEGER, state TEXT, message TEXT, payload TEXT)')
            yield db
    finally:
        db.close()


def owner_of(manager):
    from .studio_login import LoginRequired
    owner = D.identity(manager)
    if not owner:
        raise LoginRequired()
    return owner


def frontend_error(manager, body):
    owner = owner_of(manager)
    kind, file = body.get('error_type'), body.get('file')
    if kind not in ('Error', 'TypeError', 'ReferenceError', 'SyntaxError', 'RangeError', 'UnhandledRejection'):
        raise ValueError('前端异常类型不正确')
    if file not in ('agent.js', 'login.js', 'updates.js', 'output-preview.js', 'script'):
        raise ValueError('前端异常来源不正确')
    line, column = body.get('line', 0), body.get('column', 0)
    if any(type(v) is not int or not 0 <= v <= 10000000 for v in (line, column)):
        raise ValueError('前端异常位置不正确')
    D.emit(owner, 'local', 'ui.error', time.monotonic(), error=RuntimeError(), local_only=True,
           details={'stage': 'request', 'exception_type': kind, 'frames': [f'{file}:{line}:{column}']})
    return {'recorded': True}


def status(manager):
    owner = owner_of(manager)
    with _lock, connect(owner[2]) as db:
        row = db.execute('SELECT id,state,message,at FROM manual_reports WHERE owner=? ORDER BY at DESC,rowid DESC LIMIT 1', (owner[0],)).fetchone()
        if not row:
            return {'state': 'idle', 'message': '尚未主动上报日志'}
        rid, state, message, at = row
        if state in ('collecting', 'sending') and (owner[0], rid) not in _busy:
            state, message = 'error', '上次上报已中断，点击重试可继续发送同一份报告'
            db.execute('UPDATE manual_reports SET state=?,message=? WHERE id=?', (state, message, rid))
        return {'report_id': rid, 'state': state, 'message': message, 'created_at': at}


def capture(owner, device, rid, reason, hours):
    from . import updates, providers
    # Let already queued records reach disk, with a short bound; never block production.
    deadline = time.monotonic()+.5
    while D._queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(.02)
    with connect(owner[2]) as db:
        args = (owner[0], 'name:'+owner[1], int(time.time())-hours*3600)
        where = 'owner IN (?,?) AND at>=?'
        total = db.execute('SELECT COUNT(*) FROM diagnostic_recent WHERE '+where, args).fetchone()[0]
        rows = db.execute('SELECT payload FROM diagnostic_recent WHERE '+where+' ORDER BY id DESC LIMIT 200', args).fetchall()
    events = [json.loads(r[0]) for r in reversed(rows)]
    build = updates.MANAGER.verified_headers.get('X-Studio-Build', '')
    import re
    if not re.fullmatch(r'(?:[a-f0-9]{64}|source|damaged)?', build):
        build = ''
    system = platform.system()
    snapshot = dict(version=D.version(), build=build,
                    system=system if system in ('Windows', 'Linux', 'Darwin') else 'other',
                    adapter_version=safe(providers.status().get('adapter_version')),
                    recording_error=D._failed, dropped=min(D._dropped, 2147483647), omitted=max(0,total-len(events)))
    body = dict(report_id=rid, device_id=device, created_at=int(time.time()), hours=hours,
                reason=reason, snapshot=snapshot, events=events)
    while len(json.dumps(body, ensure_ascii=False).encode('utf-8')) > 250000 and events:
        events.pop(0)
        snapshot['omitted'] += 1
    return body


def _options(body):
    reason, hours = body.get('reason', 'task'), body.get('hours', 1)
    if reason not in ('task', 'network', 'interface', 'other') or type(hours) is not int or hours not in (1, 24):
        raise ValueError('请选择问题类型和最近 1 小时或 24 小时')
    return reason, hours


def export_local(manager, body):
    owner = owner_of(manager)
    rid = str(uuid.uuid4())
    report = capture(owner, manager.device_id(), rid, *_options(body))
    report['device'] = hashlib.sha256(report.pop('device_id').encode()).hexdigest()[:16]
    for event in report['events']:
        event.pop('host', None)
        (event.get('details') or {}).pop('proxy_host', None)
    if owner != owner_of(manager):
        raise ValueError('账号已切换，请重新导出')
    folder = Path.home() / 'Downloads'
    try:
        folder.mkdir(exist_ok=True)
        path = folder / f'Studio-report-{rid}.json'
        with path.open('x', encoding='utf-8') as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
    except OSError:
        raise ValueError('无法写入用户目录下的 Downloads 文件夹，请检查权限和剩余空间') from None
    return {'filename': path.name, 'count': len(report['events'])}


def network_check(manager, body):
    from . import cloud_config, network_check as checks, providers
    owner = owner_of(manager)
    pid = body.get('provider', '')
    if not isinstance(pid, str):
        raise ValueError('请选择已分配的服务商')
    targets = {'login': checks.LOGIN}
    if pid:
        if pid not in cloud_config.assigned_ids() or pid not in providers.REGISTRY:
            raise ValueError('请先选择已分配的服务商')
        targets['provider'] = checks.provider_target(cloud_config.provider(pid, {})['base_url'])
    if not _checking.acquire(blocking=False):
        raise ValueError('正在检测网络，请稍候')
    try:
        results = checks.run(targets)
        if owner != owner_of(manager):
            raise ValueError('账号已切换，请重新检测')
        for name, rows in results.items():
            label = '登录服务' if name == 'login' else '服务商'
            for index, row in enumerate(rows, 1):
                for stage, ms in (row['ms'] or {'local': 0}).items():
                    error = row.get('error', '') if stage == row['stage'] else ''
                    details = dict(provider=safe(pid) if name == 'provider' else '',
                                   stage='request', method='GET' if stage == 'http' else '', proxy_mode='direct',
                                   endpoint=f'网络检测 {label} 第{index}次 {stage.upper()}',
                                   result_state=error or 'ok', error_code=error,
                                   http_status=row.get('status', 0) if stage == 'http' else 0)
                    D.emit(owner, 'local', f'network.{name}.{stage}', time.monotonic()-ms/1000,
                           error=_network_errors.get(error, OSError)() if error else None,
                           details=details, local_only=True)
        return results
    finally:
        _checking.release()


def start(manager, body):
    owner = owner_of(manager)
    retry_id = body.get('report_id')
    reason, hours = _options(body)
    with _lock:
        if any(uid == owner[0] for uid, _ in _busy):
            raise ValueError('已有日志正在上报，请稍候')
        with connect(owner[2]) as db:
            if retry_id:
                row = db.execute('SELECT payload,state FROM manual_reports WHERE owner=? AND id=?', (owner[0], retry_id)).fetchone()
                if not row or row[1] == 'sent':
                    raise ValueError('未找到可重试的报告')
                payload = json.loads(row[0]) if row[0] else None
                if payload and '_options' in payload:
                    reason, hours = payload['_options']['reason'], payload['_options']['hours']
                    payload = None
                rid = retry_id
            else:
                rid, payload = str(uuid.uuid4()), None
                db.execute('INSERT INTO manual_reports VALUES(?,?,?,?,?,?)',
                           (rid, owner[0], int(time.time()), 'collecting', '正在收集脱敏日志',
                            json.dumps({'_options': {'reason': reason, 'hours': hours}})))
            db.execute('UPDATE manual_reports SET state=?,message=? WHERE id=?', ('collecting', '正在收集脱敏日志', rid))
            db.execute('DELETE FROM manual_reports WHERE at<? AND id<>?', (int(time.time())-D.RETENTION, rid))
            db.execute('DELETE FROM manual_reports WHERE rowid NOT IN '
                       '(SELECT rowid FROM manual_reports ORDER BY at DESC,rowid DESC LIMIT 20) '
                       'AND state NOT IN (\'collecting\',\'sending\')')
        _busy.add((owner[0], rid))
    thread = threading.Thread(target=_send, args=(manager, owner, rid, reason, hours, payload), daemon=True, name='studio-manual-report')
    try:
        thread.start()
    except Exception:
        with _lock:
            _busy.discard((owner[0], rid))
        raise
    return {'report_id': rid, 'state': 'collecting', 'message': '已开始收集，完成后将显示服务器接收结果'}


def _deliver_report(manager, owner, rid, payload):
    # The server deduplicates by (user, report_id). Only retry the frozen
    # payload while this user-initiated send is running.
    for attempt in range(3):
        try:
            return manager.send_client_report(payload, owner[0])
        except Exception as exc:
            if attempt == 2 or getattr(exc, 'status', 0) not in (502, 503, 504):
                raise
            message = f'发送暂未成功，正在重试（第 {attempt+1}/2 次）'
            with connect(owner[2]) as db:
                db.execute('UPDATE manual_reports SET message=? WHERE id=? AND owner=?',
                           (message, rid, owner[0]))
            time.sleep((1, 3)[attempt])


def _send(manager, owner, rid, reason, hours, payload):
    state, message = 'error', '日志暂存失败，请检查本机数据目录后重试'
    try:
        payload = payload or capture(owner, manager.device_id(), rid, reason, hours)
        with connect(owner[2]) as db:
            db.execute('UPDATE manual_reports SET payload=?,state=?,message=? WHERE id=? AND owner=?',
                       (json.dumps(payload, ensure_ascii=False), 'sending', '正在发送日志', rid, owner[0]))
        try:
            try:
                result = _deliver_report(manager, owner, rid, payload)
            except Exception as exc:
                if getattr(exc, 'status', 0) != 422 or not any('timing' in e for e in payload.get('events', [])):
                    raise
                import copy
                compatible = copy.deepcopy(payload)
                for event in compatible['events']:
                    event.pop('timing', None)
                result = _deliver_report(manager, owner, rid, compatible)
        except Exception as exc:
            code = getattr(exc, 'status', 0)
            auth_message = {
                'account_disabled': '账号已停用，请联系管理员；本次日志已保留',
                'account_expired': '账号使用期限已到，请联系管理员续期后重试；本次日志已保留',
                'invalid_session': '当前登录会话已失效，请重新登录同一账号后重试',
                'login_required': '登录续期未完成或会话已失效，请重新登录同一账号后重试',
                'refresh_reused': '当前登录会话已撤销，请重新登录同一账号后重试',
                'access_expired': '登录凭证续期后仍未通过，请重新登录同一账号后重试',
                'report_account_changed': '上报期间登录账号已改变，请登录原账号后重试',
            }.get(getattr(exc, 'code', ''))
            message = (auth_message or
                       ('服务端尚未支持主动日志上报，请管理员升级服务端后重试' if code in (404, 405) else
                       '日志上报鉴权未通过（HTTP 401），请重新登录同一账号后重试' if code == 401 else
                       '日志上报被拒绝（HTTP 403），请管理员检查访问权限；本次日志已保留' if code == 403 else
                       '服务端拒绝报告格式，请管理员检查客户端与服务端版本' if code in (413, 422) else
                       '日志发送未确认成功，可重试同一份报告，或点击“导出本地日志”保留本次发送记录'))
            raise
        if result.get('received') is not True or result.get('report_id') != rid:
            message = '服务端未确认接收，点击重试可继续发送同一份报告'
            raise ValueError('not_acknowledged')
        state, message = 'sent', '服务器已收到日志，请把上报编号发给管理员'
    except Exception as exc:
        if str(exc) == 'account_changed':
            message = '上报期间账号已切换，请登录原账号后重试'
    finally:
        # A visible terminal state must also be retryable. Publish the result
        # and release the in-flight marker together, under the same local lock
        # used by status/start; all network waits have already finished.
        with _lock:
            try:
                with connect(owner[2]) as db:
                    db.execute('UPDATE manual_reports SET state=?,message=? WHERE owner=? AND id=?', (state, message, owner[0], rid))
            finally:
                _busy.discard((owner[0], rid))
