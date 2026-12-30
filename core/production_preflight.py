"""Fresh, request-local production inputs; no dependency on the displayed view."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import uuid
import weakref

from . import agent_projects as A, audio_refs, submitted, video_inputs
from .incremental_files import ConcurrentChange, Reader, signature
from .local_timing import count, stage, timed_lock, record_failure
from .store import read_json

_guard = threading.Lock()
_starts = weakref.WeakValueDictionary()


@contextmanager
def starting(root):
    # Serialize competing starts for this project without owning store.LOCK.
    key = os.path.normcase(os.path.abspath(root))
    with _guard:
        lock = _starts.get(key)
        if lock is None:
            lock = _starts[key] = threading.RLock()
    with timed_lock(lock):
        yield


class Inputs:
    def __init__(self, pj):
        self.pj = pj
        self.reader = Reader()
        self.paths = {}
        self.outputs = {}
        self._submission_names = None
        self._absent = set()
        self.controls = set()
        self.control_stamps = {}
        self.data = None

    @contextmanager
    def reading(self):
        # Every click starts a fresh cycle. Fallback checks share this cycle only.
        with self.reader.cycle(force=True):
            yield self

    def path(self, rel):
        if rel not in self.paths:
            self.paths[rel] = A.inside(self.pj.root, rel)
        return self.paths[rel]

    def load(self):
        if self.data is not None:
            return self.data
        with stage('materials'):
            publication = A.scan(self.pj, background=True)
            meta = self.pj.meta()
            if meta.get('archived'):
                raise ValueError('请先恢复归档项目')
            plan = self.pj.tasks()
            chosen = read_json(self.pj.p('07_检查与记录', 'selections.json'), {}) or {}
            with stage('references'):
                audios = read_json(self.pj.p(*audio_refs.STATE.split('/')), {}) or {}
                videos = read_json(self.pj.p(*video_inputs.STATE.split('/')), {}) or {}
                rows = [video_inputs.overlay(self.pj, audio_refs.overlay(self.pj, t, audios), videos)
                        if t['kind'] == 'video' else t for t in A.task_rows(plan, legacy=True)]
                by_output = {t['output']: t['key'] for t in rows}
                for t in rows:
                    t['selected'] = chosen.get(t['key'], True)
                    t['submitted'] = None
                    t['dependencies'] = list(dict.fromkeys(by_output[r['file_ref']]
                        for r in A.references(t) if r.get('file_ref') in by_output))
            self.data = dict(publication=publication, meta=meta, tasks=rows)
            # Only small shared control files need the final store-lock check.
            control_files = [self.pj.meta_path, self.pj.tasks_path,
                self.pj.p('07_检查与记录', 'active-plan.json'),
                self.pj.p('07_检查与记录', 'selections.json'),
                self.pj.p('07_检查与记录', 'production-settings.json'),
                self.pj.p(*audio_refs.STATE.split('/')), self.pj.p(*video_inputs.STATE.split('/'))]
            if publication.get('tasks_path'):
                control_files.append(str(self.path(publication['tasks_path'])))
            self.controls.update(os.path.abspath(p) for p in control_files)
            self.capture_controls()
            return self.data

    def capture_controls(self):
        for (path, _), (stamp, _) in self.reader.seen.items():
            if path in self.controls:
                self.control_stamps.setdefault(path, stamp)

    def _list_submitted(self):
        folder = self.pj.p('07_检查与记录', 'submitted')
        try:
            count('directories_scanned')
            return {os.path.normcase(name) for name in os.listdir(folder)}
        except FileNotFoundError:
            return set()

    def submission(self, rel):
        # One shared-drive listing replaces a negative stat for every
        # unsubmitted task. Positive hits still use the consistent reader.
        with stage('submitted_scan'):
            if self._submission_names is None:
                self._submission_names = self._list_submitted()
            name = os.path.normcase(os.path.basename(submitted._path(self.pj.root, rel)))
            if name not in self._submission_names:
                self._absent.add(name)
                return None
            return submitted.load(self.pj.root, rel)

    def output(self, rel):
        if rel in self.outputs:
            count('outputs_reused')
            return self.outputs[rel][1:]
        from . import agent_runtime as R
        path = self.path(rel)
        with stage('outputs_validate'):
            stamp = signature(path)
            valid = bool(stamp and R._checked(str(path), stamp[0], stamp[1], stamp[2:]))
            if stamp is not None and signature(path) != stamp:
                raise ConcurrentChange('output_changed')
            count('outputs_checked')
        self.outputs[rel] = (stamp, valid, stamp is not None)
        return valid, stamp is not None

    def verify(self, *, controls_only=False):
        with stage('consistency'):
            try:
                stamps = {} if controls_only else {path: stamp for (path, _), (stamp, _) in self.reader.seen.items()}
                stamps.update(self.control_stamps)
                for path, stamp in stamps.items():
                    if signature(path) != stamp:
                        raise ConcurrentChange('input_changed')
                if not controls_only:
                    if self._absent and not self._absent.isdisjoint(self._list_submitted()):
                        raise ConcurrentChange('input_changed')
                    for rel, (stamp, _, _) in self.outputs.items():
                        if signature(self.paths[rel]) != stamp:
                            raise ConcurrentChange('output_changed')
            except ConcurrentChange as exc:
                record_failure(exc, 'consistency')
                raise ValueError('材料、勾选或产物在检查期间发生变化，请重新查看生产计划；尚未提交生成任务') from exc


def write_job_snapshot(path, value):
    """Only a newly-created job owns this immutable snapshot, not shared settings."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
