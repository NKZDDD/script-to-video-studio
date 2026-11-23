"""Bounded single-flight background project views. Never used for production.

All shared-drive I/O happens off the HTTP thread. A complete replacement is
published atomically; failures leave the previous confirmed view visible.
"""
import copy
from collections import OrderedDict
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
import time

from . import agent_projects as A, agent_runtime as R, cloud_diagnostics as D
from . import diagnose, local_timing as timing
from .incremental_files import ConcurrentChange, Reader, signature
from .store import read_json

INTERVAL = 5
MAX_PROJECTS = 16
_entries = OrderedDict()
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(4)


def children(folder):
    timing.count('directories_scanned')
    try:
        with os.scandir(folder) as it:
            return list(it)
    except FileNotFoundError:
        return []


class Entry:
    def __init__(self):
        self.reader = Reader()
        self.data = None
        self.checked_at = 0
        self.next_at = 0
        self.running = False
        self.error = False
        self.retrying = False
        self.failure = {}
        self.generation = 0
        self.force = False
        self.rerun = False
        self.outputs = {}
        self.publication = None
        self.release_stamp = None
        self.contract_stamp = None
        self.reported_at = 0

    def publication_view(self, pj, force):
        active_path = pj.p('07_检查与记录', 'active-plan.json')
        active = read_json(active_path, {}) or {}
        pending = []
        if pj.meta().get('workflow') == 'agent':
            # Old accepted releases never need their READY files reopened.
            for child in children(pj.p('03_提示词', 'releases')):
                if re.fullmatch(r'r\d{4,}', child.name) and int(child.name[1:]) > int(str(active.get('revision') or 'r0')[1:]):
                    pending.append((child.name, signature(Path(child.path) / 'READY.json')))
        stamp = (signature(active_path), signature(pj.tasks_path), signature(pj.meta_path), sorted(pending))
        if (force or self.publication is None or stamp != self.release_stamp or
                self.publication.get('errors') or self.publication.get('checking')):
            self.publication = A.scan(pj, background=True)
            self.release_stamp = (signature(active_path), signature(pj.tasks_path), signature(pj.meta_path), sorted(pending))
        return self.publication

    def output_states(self, pj, rows, force):
        states, fresh, directories = {}, {}, {}
        with timing.stage('outputs_scan'):
            base = Path(pj.root).resolve()
            for task in rows:
                rel = task['output']
                if (not isinstance(rel, str) or not rel or '\\' in rel or ':' in rel or
                        rel.startswith('/') or any(p in ('', '.', '..') for p in rel.split('/'))):
                    raise ValueError('invalid project output')
                parent = str(PurePosixPath(rel).parent)
                if parent not in directories:
                    folder = (base / parent).resolve()
                    if not folder.is_relative_to(base):
                        raise ValueError('output directory escapes project')
                    directories[parent] = {os.path.normcase(e.name): e for e in children(folder)}
                item = directories[parent].get(os.path.normcase(PurePosixPath(rel).name))
                if item is None:
                    states[rel] = (False, False)
                    continue
                path = Path(item.path)
                if item.is_symlink() and not path.resolve().is_relative_to(base):
                    raise ValueError('output link escapes project')
                try:
                    st = item.stat()
                except FileNotFoundError:
                    states[rel] = (False, False)
                    continue
                # Windows DirEntry.stat does not populate st_ino; its batched
                # size/write/create timestamps are comparable to os.stat.
                stamp = (st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                fresh[rel] = (stamp, path, item.is_file())
        with timing.stage('outputs_validate'):
            cached = {}
            for rel, (stamp, path, exists) in fresh.items():
                previous = self.outputs.get(rel)
                if not force and previous and previous[0] == stamp:
                    done = previous[1]
                    timing.count('outputs_reused')
                else:
                    # Own cache includes replacement identity, and force bypasses
                    # the runtime LRU. Production retains its independent checks.
                    done = exists and R._checked.__wrapped__(str(path), stamp[0], stamp[1])
                    timing.count('outputs_checked')
                    after = signature(path)
                    if after is None or after[:3] != stamp:
                        raise ConcurrentChange('output_changed')
                cached[rel] = (stamp, done)
                # Keep verified progress even if another output changes later.
                # The displayed view is still swapped only after all checks pass.
                self.outputs[rel] = cached[rel]
                states[rel] = (done, exists)
            self.outputs = cached
        timing.count('tasks', len(rows))
        return states

    def build(self, app, pj, cfg, force):
        with timing.stage('materials'):
            if not stat.S_ISDIR(Path(pj.root).stat().st_mode):
                raise FileNotFoundError('project unavailable')
            if signature(pj.meta_path) is None:
                raise FileNotFoundError('project metadata unavailable')
        with self.reader.cycle(force):
            with timing.stage('materials'):
                docs = [pj.p('00_项目说明', n) for n in
                        ('production-contract.md', 'AGENT_TASK.md', 'production.schema.json')]
                stamps = [signature(p) for p in docs]
                if force or self.contract_stamp != stamps:
                    A.update_reference_contract(pj, background=True)
                    for p in docs:
                        self.reader.invalidate(p)
                    self.contract_stamp = [signature(p) for p in docs]
                publication = self.publication_view(pj, force)
                if publication.get('tasks_path') and signature(A.inside(pj.root, publication['tasks_path'])) is None:
                    raise FileNotFoundError('accepted material unavailable')
                pointer = pj.p('07_检查与记录', 'active-plan.json')
                before = signature(pointer)
                data = A.view(pj, publication=publication,
                              output_states=lambda rows: self.output_states(pj, rows, force))
            with timing.stage('capabilities'):
                caps = app.caps_of(cfg)
            with timing.stage('configuration'):
                data['production'] = R.settings(pj, caps, cfg)
                data['failures'] = diagnose.load(pj.root)
            with timing.stage('history'):
                data['jobs'] = app.JOBS.list(project_root=pj.root)
                known = {j['id'] for j in data['jobs']}
                folders = sorted((e for e in children(pj.p('07_检查与记录', 'jobs'))
                                  if e.name.startswith('job') and e.is_dir()), key=lambda e: e.name, reverse=True)[:30]
                for folder in folders:
                    if folder.name in known:
                        continue
                    saved = read_json(os.path.join(folder.path, 'result.json'))
                    if saved:
                        data['jobs'].append(saved)
                    else:
                        snap = read_json(os.path.join(folder.path, 'snapshot.json'), {})
                        if snap:
                            data['jobs'].append(dict(id=folder.name, kind='production', status='interrupted',
                                finished=0, total=len(snap.get('tasks', [])), elapsed=0, items={},
                                logs=['上次进程结束前未保存完成回执，请核查已有产物与服务商状态后补产。']))
            with timing.stage('consistency'):
                if before != signature(pointer):
                    raise ConcurrentChange('publication_changed')
                # Verify all mutable JSON inputs as a group before swapping the view.
                for (path, _), (stamp, _) in self.reader.seen.items():
                    if signature(path) != stamp:
                        raise ConcurrentChange()
            return data


def _work(entry, app, pj, cfg, owner, generation, force):
    started, error = time.monotonic(), None
    try:
        with timing.collect() as evidence:
            try:
                # One immediate retry reuses work already verified on a slow
                # drive. Persistent writes wait for the next poll, never spin.
                previous_failure = None
                for attempt in range(2):
                    evidence.pop('failure', None)
                    try:
                        data = entry.build(app, pj, cfg, force and attempt == 0)
                        with _lock:
                            if generation == entry.generation:
                                entry.data = data
                                entry.checked_at = time.time()
                                entry.error = entry.retrying = False
                                entry.failure = {}
                        if previous_failure:
                            evidence['failure'] = previous_failure
                        break
                    except Exception as exc:
                        timing.record_failure(exc)
                        changed = isinstance(exc, ConcurrentChange)
                        with _lock:
                            current = generation == entry.generation
                            if current:
                                entry.error, entry.retrying = not changed, changed
                                entry.failure = evidence['failure']
                        if changed and current and attempt == 0:
                            previous_failure = evidence['failure']
                            timing.count('refresh_retries')
                            continue
                        error = exc
                        break
            finally:
                with _lock:
                    entry.running = False
                    entry.next_at = time.monotonic() + INTERVAL if generation == entry.generation and not entry.rerun else 0
            if error or force or evidence.get('failure') or time.monotonic()-started >= 1 or time.monotonic()-entry.reported_at >= 60:
                entry.reported_at = time.monotonic()
                D.emit(owner, 'local', '/api/agent/project/refresh', started,
                       error=error, timing=evidence)
    finally:
        _slots.release()


def request(app, pj, cfg, *, force=False, refresh=False):
    owner = D.identity()
    # Settings and diagnostics remain account-bound, even on a shared project.
    key = (os.path.normcase(pj.root), owner[0] if owner else '')
    with timing.stage('lock_wait'):
        _lock.acquire()
    try:
        entry = _entries.get(key)
        if entry is None:
            if len(_entries) >= MAX_PROJECTS:
                victim = next((k for k, e in _entries.items() if not e.running), None)
                if victim is not None:
                    del _entries[victim]
                else:
                    return {'root': pj.root, 'refresh': {'ready': False, 'state': 'queued', 'checked_at': 0}}
            entry = _entries[key] = Entry()
        _entries.move_to_end(key)
        if force:
            entry.force = True
            entry.next_at = 0
            entry.generation += 1
        elif refresh and not entry.running:
            # Ordinary refresh schedules an incremental scan. Repeated clicks
            # join an ongoing scan instead of invalidating it or its caches.
            # A previous failed image check may have been a transient open error
            # with unchanged metadata. Retain only successful validations here.
            entry.outputs = {rel: value for rel, value in entry.outputs.items() if value[1]}
            entry.next_at = 0
        if not entry.running and time.monotonic() >= entry.next_at and _slots.acquire(blocking=False):
            entry.running = True
            entry.rerun = False
            do_force, entry.force = entry.force, False
            threading.Thread(target=_work, args=(entry, app, pj, copy.deepcopy(cfg), owner,
                             entry.generation, do_force), daemon=True, name='studio-project-refresh').start()
        data = entry.data
        refresh = dict(ready=data is not None, checked_at=entry.checked_at,
                       state='error' if entry.error else 'retrying' if entry.retrying else 'refreshing' if entry.running or entry.next_at == 0 else 'ready',
                       failure=dict(entry.failure),
                       stale=entry.error or entry.retrying or entry.rerun or entry.force or bool(entry.checked_at and time.time()-entry.checked_at > INTERVAL*3))
    finally:
        _lock.release()
    with timing.stage('assemble_response'):
        result = copy.deepcopy(data) if data is not None else {'root': pj.root}
        result['refresh'] = refresh
        if data is not None:
            timing.count('snapshot_hit')
            result['running'] = {k: dict(state=(j.items.get(k) or {}).get('state', ''),
                                       msg=(j.items.get(k) or {}).get('msg', ''), job=j.id)
                                 for k, j in R.busy(app.JOBS, pj.root).items()}
        return result


def invalidate(root, *, output_only=False, production=None):
    if not root:
        return
    with _lock:
        for (path, _), entry in _entries.items():
            if path == os.path.normcase(os.path.abspath(root)):
                if production and entry.data is not None:
                    # Readers can still be copying the previous view outside this lock.
                    entry.data = dict(entry.data, production={**entry.data['production'], **production})
                if not output_only:
                    entry.generation += 1
                entry.rerun = True
                entry.next_at = 0


def confirm_change(root, operation, result):
    """Reflect confirmed selection/review writes immediately, without disk I/O.

    Copy-on-write preserves readers holding the previous immutable view. Other
    mutations schedule real file checks rather than guessing output validity.
    """
    if not root or not isinstance(result, dict):
        return
    changes = result.get('selections') if operation.endswith(('/selections', '/dependencies')) else None
    review = operation.endswith('/quality-review') and result.get('ok')
    started = operation.endswith('/start') and result.get('job_id')
    if not isinstance(changes, dict) and not review and not started:
        return
    with _lock:
        for (path, _), entry in _entries.items():
            if path != os.path.normcase(os.path.abspath(root)) or entry.data is None:
                continue
            data = copy.deepcopy(entry.data)
            for row in data['tasks']:
                if isinstance(changes, dict) and row['key'] in changes:
                    row['selected'] = changes[row['key']]
                if review and row['key'] == result.get('key'):
                    row['rejected'] = result['rejected']
                if started and row['key'] in result.get('keys', []):
                    row['selected'] = False
            selected = {r['key'] for r in data['tasks'] if r.get('selected') or r.get('done')}
            for row in data['tasks']:
                row['missing_selection'] = [k for k in row.get('dependencies', []) if k not in selected] if not row.get('done') else []
            entry.data = data
