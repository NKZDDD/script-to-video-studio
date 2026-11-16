"""Selected-scope I/O, concurrent edits, and responsiveness during slow preparation."""
import builtins
import copy
import os
from pathlib import Path
import threading

import pytest

from core import agent_runtime as R, agent_projects as A, production_preflight as P
from core import local_timing as T
from core.executor import JobManager
from core.store import LOCK, read_json, write_json
from test_agent_workspace import pj, CAPS, plan_for, publish, resolve, image, wait_job


def accepted(pj, count=2):
    publish(pj, plan_for(pj, count=count))
    assert A.scan(pj)['revision'] == 'r0001'
    return pj.tasks()['asset_tasks']


def test_small_selection_does_not_probe_unrelated_outputs_or_build_page(pj, monkeypatch):
    rows = accepted(pj, 600)
    image(str(A.inside(pj.root, rows[0]['output'])))
    inspected = []
    original = P.Inputs.output
    def output(self, rel):
        inspected.append(rel)
        return original(self, rel)
    monkeypatch.setattr(P.Inputs, 'output', output)
    monkeypatch.setattr(A, 'view', lambda *a, **kw: pytest.fail('production rebuilt page'))
    with T.collect() as evidence:
        result = R.preview(pj, {}, CAPS, resolve, only=['asset1'])
    assert result['todo'] == 1 and not result['blocked']
    assert set(inspected) == {rows[0]['output'], rows[1]['output']}
    assert evidence['counts']['outputs_checked'] == 2
    assert evidence['counts']['tasks'] == 1


def test_empty_selection_reads_no_outputs(pj, monkeypatch):
    accepted(pj)
    monkeypatch.setattr(P.Inputs, 'output', lambda *a: pytest.fail('empty selection checked outputs'))
    assert R.preview(pj, {}, CAPS, resolve, only=[])['todo'] == 0


def test_shared_reference_and_fallbacks_read_each_prompt_once(pj, monkeypatch):
    rows = accepted(pj, 4)
    image(str(A.inside(pj.root, rows[0]['output'])))
    settings = R.settings(pj, CAPS)
    settings['asset']['fallbacks'] = [dict(provider='chaomo', model='test', concurrency=1)] * 2
    write_json(pj.p('07_检查与记录', 'production-settings.json'), settings)
    paths = {os.path.abspath(str(A.inside(pj.root, t['prompt_ref']))) for t in rows[1:]}
    reads = []
    original = builtins.open
    def opened(path, *a, **kw):
        if isinstance(path, (str, os.PathLike)) and os.path.abspath(path) in paths:
            reads.append(os.path.abspath(path))
        return original(path, *a, **kw)
    monkeypatch.setattr(builtins, 'open', opened)
    with T.collect() as evidence:
        result = R.preview(pj, {}, CAPS, resolve, only=['asset1', 'asset2', 'asset3'])
    assert result['todo'] == 3 and not result['blocked']
    assert len(result['_routes']['asset']) == 2
    assert sorted(reads) == sorted(paths)
    assert evidence['counts']['outputs_checked'] == 4


def test_later_click_rechecks_deleted_output(pj):
    rows = accepted(pj, 1)
    output = A.inside(pj.root, rows[0]['output'])
    image(str(output))
    assert R.preview(pj, {}, CAPS, resolve)['reuse'] == 1
    output.unlink()
    assert R.preview(pj, {}, CAPS, resolve)['todo'] == 1


def test_preview_rejects_prompt_changed_during_validation(pj):
    rows = accepted(pj, 1)
    def editing(cfg, selection, kind):
        A.inside(pj.root, rows[0]['prompt_ref']).write_text('changed while checking', encoding='utf-8')
        return resolve(cfg, selection, kind)
    with pytest.raises(ValueError, match='发生变化'):
        R.preview(pj, {}, CAPS, editing)


def test_preflight_rejects_reference_path_escape(pj, tmp_path):
    rows = accepted(pj, 2)
    outside = tmp_path / 'outside.png'
    image(str(outside))
    image(str(A.inside(pj.root, rows[0]['output'])))
    # A malformed legacy plan must not gain a bypass through the new reader.
    active = read_json(pj.p('07_检查与记录', 'active-plan.json'))
    path = A.inside(pj.root, active['tasks_path'])
    plan = read_json(str(path))
    plan['asset_tasks'][1]['reference_images'][0]['file_ref'] = '../outside.png'
    write_json(str(path), plan)
    assert R.preview(pj, {}, CAPS, resolve, only=['asset1'])['blocked']


@pytest.mark.parametrize('operation', ['preview', 'start'])
def test_slow_preflight_does_not_block_unrelated_store_operations(pj, tmp_path, monkeypatch, operation):
    accepted(pj, 1)
    entered, release = threading.Event(), threading.Event()
    original = P.Inputs.output
    def slow(self, rel):
        entered.set()
        assert release.wait(10)
        return original(self, rel)
    monkeypatch.setattr(P.Inputs, 'output', slow)
    monkeypatch.setattr(R.produce, 'make_image_worker', fake_maker)
    results, errors = [], []
    jobs = JobManager()
    def call():
        try:
            results.append(R.preview(pj, {}, CAPS, resolve) if operation == 'preview'
                           else R.start(pj, {}, CAPS, resolve, jobs))
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=call)
    thread.start()
    try:
        assert entered.wait(10)
        assert LOCK.acquire(timeout=.5), 'slow preflight owns global file lock'
        try:
            write_json(str(tmp_path / 'unrelated.json'), {'responsive': True})
        finally:
            LOCK.release()
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive() and not errors
    if operation == 'start':
        wait_job(jobs.get(results[0]['job_id']))


def fake_maker(project, *a, **kw):
    def worker(task, log, cancel):
        image(str(A.inside(project.root, task['output'])))
        return {'output': task['output']}
    return worker


def test_slow_snapshot_does_not_hold_store_lock_and_competing_start_does_not_duplicate(pj, monkeypatch):
    accepted(pj, 1)
    entered, release, generated, finish = (threading.Event() for _ in range(4))
    original = P.write_job_snapshot
    def slow(path, value):
        entered.set()
        assert release.wait(10)
        return original(path, value)
    calls = []
    def maker(project, *a, **kw):
        def work(task, log, cancel):
            calls.append(task['key'])
            generated.set()
            assert finish.wait(10)
            return fake_maker(project)(task, log, cancel)
        return work
    monkeypatch.setattr(P, 'write_job_snapshot', slow)
    monkeypatch.setattr(R.produce, 'make_image_worker', maker)
    jobs, results, errors = JobManager(), [], []
    def start():
        try:
            results.append(R.start(pj, {}, CAPS, resolve, jobs, only=['asset0']))
        except Exception as exc:
            errors.append(exc)
    first, second = threading.Thread(target=start), threading.Thread(target=start)
    first.start()
    try:
        assert entered.wait(10)
        second.start()
        assert LOCK.acquire(timeout=.5), 'snapshot writing owns global file lock'
        LOCK.release()
        release.set()
        assert generated.wait(10)
        first.join(10)
        second.join(10)
        assert not first.is_alive() and not second.is_alive() and not errors
        assert sum(bool(r.get('job_id')) for r in results) == 1
        assert calls == ['asset0']
    finally:
        release.set()
        finish.set()
        first.join(15)
        if second.ident:
            second.join(15)
        for job in jobs.jobs.values():
            wait_job(job)


@pytest.mark.parametrize('mutation', ['prompt', 'publication', 'output', 'snapshot_error', 'cancel'])
def test_changed_or_failed_preparation_never_submits_or_leaves_active_job(pj, monkeypatch, mutation):
    rows = accepted(pj, 1)
    jobs = JobManager()
    original = P.write_job_snapshot
    def mutate(path, value):
        original(path, value)
        if mutation == 'prompt':
            A.inside(pj.root, rows[0]['prompt_ref']).write_text('new prompt', encoding='utf-8')
        elif mutation == 'publication':
            path = pj.p('07_检查与记录', 'active-plan.json')
            data = read_json(path); data['revision'] = 'r0002'
            write_json(path, data)
        elif mutation == 'output':
            image(str(A.inside(pj.root, rows[0]['output'])))
        elif mutation == 'snapshot_error':
            raise OSError('simulated unavailable share')
        else:
            next(iter(jobs.jobs.values())).cancel()
    monkeypatch.setattr(P, 'write_job_snapshot', mutate)
    monkeypatch.setattr(R.produce, 'make_image_worker', lambda *a, **kw: pytest.fail('prepared task was submitted'))
    with pytest.raises((ValueError, OSError)):
        R.start(pj, {}, CAPS, resolve, jobs)
    assert jobs.active_count() == 0 and not R.busy(jobs, pj.root)
    assert all(j.finished_at is not None for j in jobs.jobs.values())
    assert read_json(pj.p('07_检查与记录', 'selections.json'), {}).get('asset0', True)


def test_start_freezes_each_original_prompt_from_its_single_read(pj, monkeypatch):
    rows = accepted(pj, 1)
    source = str(A.inside(pj.root, rows[0]['prompt_ref']))
    reads, original = [], builtins.open
    def opened(path, *a, **kw):
        if str(path) == source:
            reads.append(path)
        return original(path, *a, **kw)
    monkeypatch.setattr(builtins, 'open', opened)
    monkeypatch.setattr(R.produce, 'make_image_worker', fake_maker)
    jobs = JobManager()
    result = R.start(pj, {}, CAPS, resolve, jobs)
    wait_job(jobs.get(result['job_id']))
    assert len(reads) == 1
    snapshot = read_json(pj.p('07_检查与记录', 'jobs', result['job_id'], 'snapshot.json'))
    assert A.inside(pj.root, snapshot['tasks'][0]['prompt_ref']).read_text(encoding='utf-8') == '生成测试图片'
