"""Incremental display must stay responsive without weakening production checks."""
import copy
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from core import agent_projects as A, agent_runtime as R, local_timing as T, project_snapshot as P
from core.executor import JobManager
from core.incremental_files import ConcurrentChange, Reader
from core.store import LOCK, read_json, write_json
from server import agent_api
from test_agent_workspace import pj, CAPS, plan_for, publish, image, resolve


@pytest.fixture
def env(pj, monkeypatch):
    publish(pj, plan_for(pj))
    A.scan(pj)
    for t in A.task_rows(pj.tasks()):
        image(pj.p(*t['output'].split('/')))
    cfg = {'projects_dir': str(Path(pj.root).parent)}
    app = SimpleNamespace(caps_of=lambda cfg: CAPS, JOBS=JobManager(), load_config=lambda: cfg)
    from collections import OrderedDict
    monkeypatch.setattr(P, '_entries', OrderedDict())
    monkeypatch.setattr(P.D, 'identity', lambda: None)
    monkeypatch.setattr(P.D, 'emit', lambda *a, **k: None)
    yield pj, app, cfg
    deadline = time.monotonic()+5
    while any(e.running for e in P._entries.values()) and time.monotonic() < deadline:
        time.sleep(.01)
    assert not any(e.running for e in P._entries.values())


def built(entry, app, pj, cfg, force=False):
    with T.collect() as evidence:
        result = entry.build(app, pj, cfg, force)
    return result, T.clean(evidence)


def wait_view(app, pj, cfg):
    deadline = time.monotonic()+5
    while time.monotonic() < deadline:
        value = P.request(app, pj, cfg)
        if value['refresh']['ready'] and value['refresh']['state'] == 'ready':
            return value
        time.sleep(.01)
    raise AssertionError(value)


def test_unchanged_material_reuses_json_and_image_validation(env):
    pj, app, cfg = env
    entry = P.Entry()
    first, cold = built(entry, app, pj, cfg)
    second, warm = built(entry, app, pj, cfg)
    assert second == first
    assert cold['counts']['files_read'] > 0
    assert warm['counts'].get('files_read', 0) == 0
    assert warm['counts'].get('outputs_checked', 0) == 0
    assert warm['counts']['outputs_reused'] == 2
    assert all(t['done'] and t['exists'] for t in second['tasks'])
    assert {'materials', 'references', 'outputs_scan', 'outputs_validate', 'history', 'capabilities'} <= warm['stages_ms'].keys()


def test_manual_refresh_schedules_incremental_scan_without_rechecking_unchanged_images(env, monkeypatch):
    pj, app, cfg = env
    wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    before = entry.checked_at
    monkeypatch.setattr(R._checked, '__wrapped__', lambda *a: pytest.fail('unchanged image decoded again'))
    agent_api.get(app, '/api/agent/project', {'root': [pj.root], 'incremental': ['1'], 'refresh': ['1']})
    assert all(t['done'] for t in wait_view(app, pj, cfg)['tasks'])
    assert entry.checked_at > before


def test_saved_model_is_visible_while_an_older_scan_is_finishing(env, monkeypatch):
    pj, app, cfg = env
    first = wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    build = entry.build
    scanned, release = threading.Event(), threading.Event()

    def delayed(*args):
        data = build(*args)
        scanned.set()
        assert release.wait(5)
        return data

    monkeypatch.setattr(entry, 'build', delayed)
    P.request(app, pj, cfg, refresh=True)
    try:
        assert scanned.wait(3)
        row = dict(first['production']['video'], model='new-video')
        confirmed = agent_api.post(app, '/api/agent/production-settings',
                                   {'root': pj.root, 'settings': {'video': row}})['settings']['video']
        view = P.request(app, pj, cfg)
        assert view['production']['video'] == confirmed
        assert view['production']['asset'] == first['production']['asset']
        assert first['production']['video']['model'] == 'test-video'
    finally:
        release.set()
    deadline = time.monotonic() + 3
    while entry.running and time.monotonic() < deadline:
        time.sleep(.01)
    assert not entry.running and entry.data['production']['video'] == confirmed
    saved = R.settings(pj, CAPS, cfg)
    assert saved['video'] == confirmed
    saved['video']['model'] = 'shared-drive-edit'
    write_json(pj.p('07_检查与记录', 'production-settings.json'), saved)
    assert wait_view(app, pj, cfg)['production']['video']['model'] == 'shared-drive-edit'


def test_manual_refresh_retries_failed_validation_even_when_metadata_is_unchanged(env, monkeypatch):
    pj, app, cfg = env
    real = R._checked.__wrapped__
    checked = []
    def temporarily_unreadable(path, *args):
        return False if Path(path).name == 'asset0.png' else real(path, *args)
    monkeypatch.setattr(R._checked, '__wrapped__', temporarily_unreadable)
    first = wait_view(app, pj, cfg)
    assert not first['tasks'][0]['done'] and first['tasks'][1]['done']
    def recovered(path, *args):
        checked.append(Path(path).name)
        return real(path, *args)
    monkeypatch.setattr(R._checked, '__wrapped__', recovered)
    P.request(app, pj, cfg, refresh=True)
    assert all(t['done'] for t in wait_view(app, pj, cfg)['tasks'])
    assert checked == ['asset0.png'], 'good unchanged images must retain their cache'


def test_output_change_keeps_prior_validations_for_retry(env, monkeypatch):
    pj, app, cfg = env
    entry = P.Entry()
    real = R._checked.__wrapped__
    changed = []
    def validate(path, *args):
        value = real(path, *args)
        if Path(path).name == 'asset1.png' and not changed:
            changed.append(path)
            with open(path, 'ab') as out:
                out.write(b'changed')
        return value
    monkeypatch.setattr(R._checked, '__wrapped__', validate)
    with pytest.raises(ConcurrentChange):
        built(entry, app, pj, cfg)
    view, stats = built(entry, app, pj, cfg)
    assert len(view['tasks']) == 2
    assert stats['counts']['outputs_reused'] == stats['counts']['outputs_checked'] == 1


def test_continuous_writes_retry_boundedly_keep_view_and_recover(env, monkeypatch):
    pj, app, cfg = env
    first = wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    path = Path(pj.p('07_检查与记录', 'selections.json'))
    real = entry.output_states
    attempts = []
    def external(*args):
        result = real(*args)
        attempts.append(1)
        path.write_text(json.dumps({'asset0': bool(len(attempts) % 2), 'revision': len(attempts)}), encoding='utf-8')
        return result
    monkeypatch.setattr(entry, 'output_states', external)
    P.request(app, pj, cfg, refresh=True)
    deadline = time.monotonic()+3
    while entry.running and time.monotonic() < deadline:
        time.sleep(.01)
    value = P.request(app, pj, cfg)
    assert len(attempts) == 2 and not entry.running
    assert value['tasks'] == first['tasks']
    assert value['refresh']['state'] == 'retrying' and not entry.error
    assert value['refresh']['failure'] == dict(stage='consistency', reason='input_changed', exception='ConcurrentChange')
    assert value['refresh']['checked_at'] == first['refresh']['checked_at']
    monkeypatch.setattr(entry, 'output_states', real)
    P.request(app, pj, cfg, refresh=True)
    recovered = wait_view(app, pj, cfg)
    assert not recovered['tasks'][0]['selected']
    assert not recovered['refresh']['failure']


def test_one_concurrent_write_recovers_in_same_worker_without_force_revalidation(env, monkeypatch):
    pj, app, cfg = env
    first = wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    real = entry.build
    forces = []
    def build(app, pj, cfg, force):
        forces.append(force)
        data = real(app, pj, cfg, force)
        if len(forces) == 1:
            raise ConcurrentChange('publication_changed')
        return data
    monkeypatch.setattr(entry, 'build', build)
    P.request(app, pj, cfg, force=True)
    recovered = wait_view(app, pj, cfg)
    assert forces == [True, False]
    assert recovered['tasks'] == first['tasks'] and not recovered['refresh']['failure']


def test_refresh_click_during_active_read_joins_work_without_invalidating_it(env, monkeypatch):
    pj, app, cfg = env
    wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    real = entry.build
    entered, release = threading.Event(), threading.Event()
    calls = []
    def build(*args):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return real(*args)
    monkeypatch.setattr(entry, 'build', build)
    P.request(app, pj, cfg, refresh=True)
    try:
        assert entered.wait(1)
        generation = entry.generation
        for _ in range(5):
            assert P.request(app, pj, cfg, refresh=True)['tasks']
        assert len(calls) == 1 and generation == entry.generation
    finally:
        release.set()
    assert wait_view(app, pj, cfg)['tasks']


def test_obsolete_worker_failure_cannot_mark_newer_view_as_error(env, monkeypatch):
    pj, app, cfg = env
    wait_view(app, pj, cfg)
    entry = next(iter(P._entries.values()))
    def obsolete(*args):
        P.invalidate(pj.root)
        raise PermissionError('private path')
    monkeypatch.setattr(entry, 'build', obsolete)
    assert P._slots.acquire(blocking=False)
    P._work(entry, app, pj, cfg, None, entry.generation, False)
    assert not entry.error and not entry.failure and entry.next_at == 0


def test_reader_detects_replaced_invalid_json_and_preserves_cache_on_failed_cycle(tmp_path, monkeypatch):
    import core.incremental_files as I
    path = tmp_path/'state.json'
    path.write_text('{"value":1}', encoding='utf-8')
    other = tmp_path/'other.json'
    other.write_text('{"value":2}', encoding='utf-8')
    reader = Reader()
    with reader.cycle():
        reader.read(path)
        reader.read(other)
    real = I.json.load
    def torn(f):
        f.close()
        path.write_text('{"value":3}', encoding='utf-8')
        raise json.JSONDecodeError('private contents', 'private path', 0)
    monkeypatch.setattr(I.json, 'load', torn)
    with pytest.raises(ConcurrentChange):
        with reader.cycle(force=True):
            reader.read(path)
    assert len(reader.cache) == 2
    monkeypatch.setattr(I.json, 'load', real)
    with reader.cycle():
        assert reader.read(path) == {'value': 3}
    assert len(reader.cache) == 1


def test_external_replace_delete_and_force_only_revalidate_affected_output(env):
    pj, app, cfg = env
    entry = P.Entry()
    built(entry, app, pj, cfg)
    target = Path(pj.p('02_固定资产', 'asset0.png'))
    target.write_bytes(b'corrupt image' * 100)
    view, stats = built(entry, app, pj, cfg)
    assert stats['counts']['outputs_checked'] == 1
    assert stats['counts']['outputs_reused'] == 1
    assert not view['tasks'][0]['done'] and view['tasks'][0]['exists']
    target.unlink()
    view, stats = built(entry, app, pj, cfg)
    assert not view['tasks'][0]['exists']
    image(target)
    view, stats = built(entry, app, pj, cfg, True)
    assert all(t['done'] for t in view['tasks'])
    assert stats['counts']['outputs_checked'] == 2


def test_reference_files_read_once_for_many_video_tasks(env, monkeypatch):
    from core import audio_refs, video_inputs
    pj, app, cfg = env
    plan = pj.tasks()
    plan['video_tasks'] = [dict(key=f'v{i}', output=f'05_分段视频/v{i}.mp4', reference_images=[]) for i in range(100)]
    monkeypatch.setattr(pj, 'tasks', lambda: copy.deepcopy(plan))
    reads = []
    original = read_json
    for module in (audio_refs, video_inputs):
        monkeypatch.setattr(module, 'read_json', lambda *a, **kw: pytest.fail('per-task reference read'))
    monkeypatch.setattr(A, 'read_json', lambda path, *a, **kw: (reads.append(path), original(path, *a, **kw))[1])
    built(P.Entry(), app, pj, cfg)
    assert sum(p.endswith('reference-audios.json') for p in reads) == 1
    assert sum(p.endswith('reference-videos.json') for p in reads) == 1


def test_slow_drive_does_not_block_get_or_other_store_users_and_is_single_flight(env, monkeypatch):
    pj, app, cfg = env
    entered, release = threading.Event(), threading.Event()
    original = P.Entry.build
    calls = []
    def slow(self, *args):
        calls.append(1)
        entered.set()
        assert release.wait(4)
        return original(self, *args)
    monkeypatch.setattr(P.Entry, 'build', slow)
    try:
        start = time.monotonic()
        cold = agent_api.get(app, '/api/agent/project', {'root': [pj.root], 'incremental': ['1']})
        assert time.monotonic()-start < .3 and not cold['refresh']['ready']
        assert entered.wait(1)
        assert LOCK.acquire(timeout=.2)
        LOCK.release()
        for _ in range(5):
            assert not P.request(app, pj, cfg)['refresh']['ready']
        assert len(calls) == 1
    finally:
        release.set()
    assert wait_view(app, pj, cfg)['tasks']


def test_failed_refresh_keeps_confirmed_view_and_exposes_stale_state(env, monkeypatch):
    pj, app, cfg = env
    first = wait_view(app, pj, cfg)
    monkeypatch.setattr(P.Entry, 'build', lambda *a: (_ for _ in ()).throw(OSError('private network path')))
    P.request(app, pj, cfg, force=True)
    deadline = time.monotonic()+2
    while any(e.running for e in P._entries.values()) and time.monotonic() < deadline:
        time.sleep(.01)
    failed = P.request(app, pj, cfg)
    assert failed['tasks'] == first['tasks']
    assert failed['refresh']['stale'] and failed['refresh']['state'] == 'error'
    assert 'private network path' not in json.dumps(failed)


def test_completed_task_and_mutations_schedule_refresh(env):
    pj, app, cfg = env
    wait_view(app, pj, cfg)
    e = next(iter(P._entries.values()))
    result = agent_api.post(app, '/api/agent/selections', {'root': pj.root, 'changes': {'asset0': False}})
    assert result['ok'] and e.next_at == 0
    assert not e.data['tasks'][0]['selected'], 'confirmed clicks must not flicker back while shared drive refreshes'
    assert not wait_view(app, pj, cfg)['tasks'][0]['selected']
    parent = app.JOBS.create('production', 1, 1, project_root=pj.root)
    child = R.ChildJob(parent, 'asset', 1, 1, {'provider': 'x', 'model': 'x'})
    child.set_item('asset0', state='ok')
    assert e.next_at == 0


def test_new_publication_switches_whole_plan_and_missing_accepted_file_is_not_empty(env):
    pj, app, cfg = env
    entry = P.Entry()
    built(entry, app, pj, cfg)
    next_plan = plan_for(pj, revision='r0002', count=3)
    publish(pj, next_plan)
    view, stats = built(entry, app, pj, cfg)
    assert view['publication']['revision'] == 'r0002' and len(view['tasks']) == 3
    accepted = A.inside(pj.root, view['publication']['tasks_path'])
    accepted.unlink()
    with pytest.raises(OSError, match='accepted material'):
        built(entry, app, pj, cfg)


def test_caches_are_account_bound(env, monkeypatch):
    pj, app, cfg = env
    monkeypatch.setattr(P.D, 'identity', lambda: ('account-a', 'a', 'not-used'))
    wait_view(app, pj, cfg)
    monkeypatch.setattr(P.D, 'identity', lambda: ('account-b', 'b', 'not-used'))
    second = P.request(app, pj, cfg)
    assert not second['refresh']['ready']
    wait_view(app, pj, cfg)
    assert len(P._entries) == 2


def test_production_preflight_reads_real_files_even_with_warm_done_snapshot(env):
    pj, app, cfg = env
    view = wait_view(app, pj, cfg)
    assert all(t['done'] for t in view['tasks'])
    Path(pj.p('02_固定资产', 'asset0.png')).unlink()
    actual = R.preview(pj, cfg, CAPS, resolve, only=['asset0'])
    assert actual['todo'] == 1 and actual['_tasks'][0]['key'] == 'asset0'


def test_invalid_json_and_mid_refresh_material_change_never_publish_partial_view(env, monkeypatch):
    pj, app, cfg = env
    entry = P.Entry()
    built(entry, app, pj, cfg)
    path = Path(pj.p('07_检查与记录', 'selections.json'))
    path.write_text('{broken', encoding='utf-8')
    with pytest.raises(json.JSONDecodeError):
        built(entry, app, pj, cfg)
    write_json(str(path), {'asset0': True})
    real = entry.output_states
    # write_json invalidates the current read transaction. Active inputs must be
    # rechecked too, so an external atomic replace is used for the race.
    def external(*args):
        result = real(*args)
        path.write_text('{"asset0":false}', encoding='utf-8')
        return result
    monkeypatch.setattr(entry, 'output_states', external)
    with pytest.raises(OSError, match='changed'):
        built(entry, app, pj, cfg)


def test_cached_display_does_not_trust_unregistered_roots(env, monkeypatch):
    pj, app, cfg = env
    monkeypatch.setattr(agent_api.os.path, 'isdir', lambda _: pytest.fail('HTTP thread touched shared disk'))
    with pytest.raises(ValueError, match='未登记'):
        agent_api.get(app, '/api/agent/project', {'root': ['C:/not-registered/x'], 'incremental': ['1']})


def test_dependencies_checks_only_selected_graph_and_updates_confirmed_selection(env, monkeypatch):
    pj, app, cfg = env
    A.select(pj, {'asset0': False, 'asset1': True})
    for row in A.task_rows(pj.tasks()):
        Path(pj.p(*row['output'].split('/'))).unlink()
    wait_view(app, pj, cfg)
    monkeypatch.setattr(A, 'view', lambda *a, **kw: pytest.fail('dependency action rebuilt entire view'))
    checked = []
    monkeypatch.setattr(R, 'valid_output', lambda path: checked.append(Path(path).name) or False)
    result = agent_api.post(app, '/api/agent/dependencies', {'root': pj.root})
    assert result['selections'] == {'asset0': True, 'asset1': True}
    assert checked == ['asset1.png', 'asset0.png']
    assert all(t['selected'] for t in next(iter(P._entries.values())).data['tasks'])


def test_reader_rejects_torn_files_and_never_holds_global_lock(tmp_path):
    path = tmp_path/'state.json'
    write_json(str(path), {'value': 1})
    reader = Reader()
    entered = threading.Event()
    def read():
        with reader.cycle():
            assert read_json(str(path)) == {'value': 1}
        entered.set()
    with LOCK:
        thread = threading.Thread(target=read)
        thread.start()
        assert entered.wait(1), 'background read blocked on global lock'
    thread.join()


def test_missing_required_text_remains_an_error_in_incremental_reads(tmp_path):
    from core.store import read_text
    with Reader().cycle():
        with pytest.raises(FileNotFoundError):
            read_text(str(tmp_path/'missing-document.md'))


def test_new_release_validation_is_single_flight_without_global_lock_or_deadlock(env, monkeypatch):
    pj, app, cfg = env
    publish(pj, plan_for(pj, revision='r0002', count=3))
    entered, release = threading.Event(), threading.Event()
    real = A.validate_release
    calls, result = [], []
    def slow(*args):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return real(*args)
    monkeypatch.setattr(A, 'validate_release', slow)
    def validate():
        with Reader().cycle():
            result.append(A.scan(pj, background=True))
    worker = threading.Thread(target=validate)
    worker.start()
    try:
        assert entered.wait(1)
        assert LOCK.acquire(timeout=.2), 'background validation held the global store lock'
        try:
            previous = A.scan(pj)
            assert previous['revision'] == 'r0001' and previous['checking']
            assert len(calls) == 1
        finally:
            LOCK.release()
    finally:
        release.set()
        worker.join(4)
    assert not worker.is_alive() and result[0]['revision'] == 'r0002'
