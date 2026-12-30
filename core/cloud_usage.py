"""Durable, credential-free client report outbox. Not an authoritative billing ledger."""
import contextvars
import functools
import json
import sqlite3
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path

from . import paths
from . import usage_delivery

_current = contextvars.ContextVar('cloud_usage', default=None)
_lock = threading.RLock()
_unwritten = {}
_workers = weakref.WeakSet()
_error = ''


@contextmanager
def connection():
    path = Path(paths.data_dir()) / 'usage-outbox.sqlite3'
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        usage_delivery.initialize(db, batch=False)
        with db:
            yield db
    finally:
        db.close()


def persist(owner, event):
    global _error
    try:
        with _lock, connection() as db:
            db.execute('INSERT INTO reports VALUES(?,?,?,?,1) ON CONFLICT(owner,event_id) DO UPDATE SET '
                       'sequence=excluded.sequence,payload=excluded.payload,dirty=1 '
                       'WHERE reports.sequence<=excluded.sequence',
                       (owner, event['event_id'], event['sequence'], json.dumps(event)))
        with _lock:
            key = owner, event['event_id']
            if key in _unwritten and _unwritten[key][0]['sequence'] <= event['sequence']:
                _unwritten.pop(key)
            _error = ''
    except (OSError, sqlite3.Error):
        with _lock:
            _unwritten[owner, event['event_id']] = (dict(event),)
            _error = '用量记录暂存失败，请检查数据目录和磁盘空间；生成结果不会因此重新提交'


def note(status, task_id=None):
    ctx = _current.get()
    if not ctx or not ctx.get('event'):
        return
    e = ctx['event']
    e.update(status=status, updated_at=int(time.time()), sequence=e['sequence']+1)
    if task_id:
        e['task_id'] = str(task_id)[:200]
    persist(ctx['owner'], e)


def begin():
    ctx = _current.get()
    if not ctx:
        return
    if ctx.get('event'):
        if ctx['event']['status'] in ('unknown', 'pending', 'submitted'):
            from .apiutil import ApiError, TASK_FATAL
            raise ApiError('上次提交尚待核对，请按原任务取回结果', kind=TASK_FATAL, err_code='submit_uncertain')
        note('failed')  # The preceding attempt was retried before a task ID was obtained.
    now = int(time.time())
    e = dict(event_id=str(uuid.uuid4()), sequence=1, provider=ctx['provider'][:64], model=ctx['model'][:200],
             kind=ctx['kind'], source=ctx['source'], assignment_id=ctx.get('assignment_id', ''),
             key_id=ctx.get('key_id', ''), key_name=ctx.get('key_name', ''),
             task_id='', status='attempted', resumed=False, started_at=now, updated_at=now)
    from . import cloud_config, cloud_usage
    item = dict(provider=e['provider'], model=e['model'], kind=e['kind'], units=ctx['units'])
    try:
        ctx['billing'] = usage_delivery.reserve(cloud_usage, ctx['owner'], e, cloud_config.reserve_quota, item)
    except (sqlite3.Error, OSError) as exc:
        from .apiutil import ApiError, TASK_FATAL
        raise ApiError('无法写入用量记录，尚未提交。检查数据目录和磁盘空间后重试', kind=TASK_FATAL,
                       err_code='usage_disk') from exc
    ctx['event'] = e


def reference():
    ctx = _current.get()
    if ctx and ctx.get('event'):
        return {'owner': ctx['owner'], 'event': dict(ctx['event'])}
    return None


def tracked(fn):
    @functools.wraps(fn)
    def wrapped(pj, task, out, prov, rec, *, meta, **kw):
        from .apiutil import ApiError, TASK_FATAL
        assignment = meta.get('_usage') or {}
        saved = (rec or {}).get('_usage_ref') or {}
        uid = assignment.get('owner')
        if not uid:
            from . import cloud_config
            if not rec and cloud_config.owner():
                raise ApiError('旧任务缺少额度归属，请在当前账号重新建立任务再提交', kind=TASK_FATAL)
            meta = {k: v for k, v in meta.items() if k not in ('_usage', '_usage_kind', '_usage_seconds')}
            return fn(pj, task, out, prov, rec, meta=meta, **kw)
        if saved.get('owner') and saved['owner'] != uid:
            raise ApiError('该任务属于另一个 Studio 账号，请切回原账号取回；不会重新生成', kind=TASK_FATAL)
        ctx = dict(assignment, provider=meta.get('provider', ''), model=meta.get('model', ''),
                   kind='video' if meta.get('_usage_kind') == 'video' else 'image',
                   units=meta.get('_usage_seconds') if meta.get('_usage_kind')=='video' else 1)
        meta = {k: v for k, v in meta.items() if k != '_usage_seconds'}
        if rec:
            ctx['event'] = saved.get('event')
            if ctx['event']:
                try:
                    with _lock, connection() as db:
                        row = db.execute('SELECT payload FROM reports WHERE owner=? AND event_id=?',
                                         (uid, ctx['event']['event_id'])).fetchone()
                    if row:
                        ctx['event'] = json.loads(row[0])
                except (OSError, sqlite3.Error, ValueError):
                    # There is already a provider ID and project receipt. Recovery
                    # is a read, never a new generation. note() retries persistence.
                    pass
            else:
                now = int(time.time())
                ctx['event'] = dict(event_id=str(uuid.uuid4()), sequence=1, provider=ctx['provider'][:64],
                    model=ctx['model'][:200], kind=ctx['kind'], source='unknown', assignment_id='',
                    task_id=str(rec['task_id'])[:200], status='pending', resumed=True, started_at=now, updated_at=now)
        token = _current.set(ctx)
        try:
            if rec:
                note('pending', rec['task_id'])
                from . import submitted
                # Preserve identity for another restart even when a custom resume never calls remember().
                submitted.update_usage(pj.root, task['output'], reference())
            result = fn(pj, task, out, prov, rec, meta=meta, **kw)
            if 'output_ms' in (ctx.get('event') or {}):
                from .billing_media import mp4_duration_ms
                ctx['event']['output_ms'] = mp4_duration_ms(out) or ctx['event']['output_ms']
            note('completed')
            return result
        except Exception as exc:
            from . import submitted
            pending = submitted.load(pj.root, task['output'])
            code = getattr(exc, 'err_code', '')
            if pending or code in ('result_download_failed', 'result_invalid', 'submitted_pending'):
                note('pending')
            else:
                http_status = getattr(exc, 'status', 0) or 0
                rejected = (isinstance(http_status, int) and 400 <= http_status < 500
                            and http_status not in (408, 409, 425))
                definite = rejected or code in ('relay_not_submitted', 'provider_task_failed', 'upstream_rejected')
                definite = definite or getattr(exc, 'provider_task_failed', False) or getattr(exc, 'not_submitted', False)
                uncertain = code == 'submit_uncertain' or (ctx.get('billing') and not definite)
                note('unknown' if uncertain else 'failed')
            raise
        finally:
            _current.reset(token)
    return wrapped


def _flush(owner):
    with _lock:
        for key, args in list(_unwritten.items()):
            if key[0] == owner:
                persist(owner, *args)


def pending(owner, limit=20):
    _flush(owner)
    with _lock, connection() as db:
        return usage_delivery.pending(db, owner, limit)


def acknowledge(owner, events):
    with _lock, connection() as db:
        usage_delivery.acknowledge(db, owner, events)


def status(owner):
    if not owner:
        return {'pending': 0, 'error': _error}
    try:
        with _lock, connection() as db:
            error = _error
            if any(uid == owner for uid, _ in _unwritten):
                error = '用量记录暂存失败，将在磁盘恢复后补报，请勿退出'
            return usage_delivery.status(db, owner, error)
    except (OSError, sqlite3.Error):
        return {'pending': None, 'error': '用量暂存目录不可用'}


def recover_interrupted(owner):
    with _lock, connection() as db:
        usage_delivery.recover(db, owner)


def start_sender(manager):
    with _lock:
        if manager in _workers:
            return
        _workers.add(manager)
    reference = weakref.ref(manager)
    def run():
        recovered = set()
        sender = usage_delivery.Sender()
        while True:
            time.sleep(5)
            active = reference()
            if active is None:
                return
            try:
                owner = (active.user or {}).get('id')
                if owner and owner not in recovered:
                    recover_interrupted(owner)
                    recovered.add(owner)
                sender.tick(active)
            except Exception:
                pass  # Keep durable records; the UI shows pending count. Never retry generation.
            try:
                from . import cloud_diagnostics
                cloud_diagnostics.send(active)
            except Exception:
                pass  # Offline/old servers retain a bounded local outbox; never block UI.
            finally:
                del active
    threading.Thread(target=run, name='studio-usage-upload', daemon=True).start()


def copy_outbox(destination):
    if not (Path(paths.data_dir()) / 'usage-outbox.sqlite3').exists():
        return
    with _lock, connection() as source:
        target = sqlite3.connect(Path(destination) / 'usage-outbox.sqlite3')
        try:
            source.backup(target)
        finally:
            target.close()
