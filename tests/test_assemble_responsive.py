"""Slow assembly I/O must not hold the lock used by every local API's config read."""
import builtins
import os
import threading
from pathlib import Path

import pytest

from core import assemble, store


@pytest.fixture
def project(tmp_path):
    pj = store.Project(str(tmp_path / 'project'))
    pj.save_meta({'title': 'test'})
    pj.save_tasks({'video_tasks': [
        {'key': 'v1', 'episode': 'EP01', 'output': '05_分段视频/v1.mp4'},
        {'key': 'v2', 'episode': 'EP02', 'output': '05_分段视频/v2.mp4'}]})
    return pj


def assert_local_read_responsive(tmp_path, action, entered, release):
    config = str(tmp_path / 'config.json')
    store.write_json(config, {'local': True})
    errors, values = [], []
    def run():
        try:
            action()
        except BaseException as e:
            errors.append(e)
    worker = threading.Thread(target=run, daemon=True)
    reader = threading.Thread(target=lambda: values.append(store.read_json(config)), daemon=True)
    worker.start()
    try:
        assert entered.wait(3), 'did not enter simulated slow project I/O'
        reader.start()
        reader.join(.8)
        assert values == [{'local': True}], 'project I/O blocked unrelated local config read'
    finally:
        release.set()
        worker.join(5)
        if reader.ident:
            reader.join(5)
    assert not worker.is_alive()
    assert not errors, errors


def test_slow_assembly_plan_does_not_block_local_config(project, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real_open = builtins.open
    def slow_open(path, *args, **kwargs):
        if os.fspath(path) == project.tasks_path:
            entered.set()
            assert release.wait(5)
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(builtins, 'open', slow_open)
    assert_local_read_responsive(tmp_path, lambda: assemble.plan(project, ['EP01', 'EP02']), entered, release)


def test_slow_completed_master_record_does_not_block_local_config(project, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real_replace = os.replace
    def slow_replace(src, dst):
        if Path(dst).suffix == '.json' and 'MASTER' in str(dst):
            entered.set()
            assert release.wait(5)
        return real_replace(src, dst)
    def join(ff, paths, partial, *args, **kwargs):
        partial.write_bytes(b'test master')
        return '', 'test'
    monkeypatch.setattr(assemble.os, 'replace', slow_replace)
    monkeypatch.setattr(assemble, '_join', join)
    monkeypatch.setattr(assemble.R, 'valid_output', lambda path: True)
    monkeypatch.setattr(assemble.probe, 'find_ffmpeg', lambda: 'ffmpeg')
    assert_local_read_responsive(tmp_path, lambda: assemble.build(project, ['EP01']), entered, release)


def test_plan_reads_tasks_once_and_preflight_reads_fresh_inputs(project, monkeypatch):
    calls = []
    original = project.tasks
    def tasks():
        calls.append(1)
        return original()
    monkeypatch.setattr(project, 'tasks', tasks)
    monkeypatch.setattr(assemble.R, 'valid_output', lambda path: True)
    assert len(assemble.plan(project, ['EP01', 'EP02'])['rows']) == 2
    assert len(calls) == 1
    project.save_tasks({'video_tasks': [{'key': 'new', 'episode': 'EP03', 'output': '05_分段视频/new.mp4'}]})
    from core.executor import JobManager
    jobs = JobManager()
    with pytest.raises(ValueError, match='这些集没有分段视频'):
        assemble.start(project, ['EP01'], ['05_分段视频/v1.mp4'], jobs)
    assert not jobs.jobs
    monkeypatch.setattr(assemble.R, 'valid_output', lambda path: False)
    with pytest.raises(ValueError, match='不存在或不是有效的视频'):
        assemble.start(project, ['EP03'], ['05_分段视频/new.mp4'], jobs)
    assert not jobs.jobs


def test_assembly_record_write_failure_keeps_complete_old_record(tmp_path, monkeypatch):
    record = tmp_path / 'result.json'
    store.write_json(str(record), {'old': True})
    def denied(*args):
        raise PermissionError('busy')
    monkeypatch.setattr(assemble.os, 'replace', denied)
    monkeypatch.setattr(assemble.time, 'sleep', lambda _: None)
    with pytest.raises(PermissionError):
        assemble._write_record(record, {'new': True})
    assert store.read_json(str(record)) == {'old': True}
    assert list(tmp_path.iterdir()) == [record]
