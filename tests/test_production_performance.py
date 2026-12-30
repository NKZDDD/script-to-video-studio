from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from types import SimpleNamespace

import pytest

from core import local_timing, production_preflight, studio_login, submitted


def test_bulk_submission_preflight_rechecks_directory(tmp_path, monkeypatch):
    pj = SimpleNamespace(root=str(tmp_path),p=lambda *p: str(tmp_path.joinpath(*p)))
    inp = production_preflight.Inputs(pj)
    calls = []
    original = submitted.load
    def traced(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(submitted, 'load', traced)
    with inp.reading(), local_timing.collect() as timing:
        for i in range(1000):
            assert inp.submission(str(i)) is None
        inp.verify()
        assert timing['counts']['directories_scanned']==2
        assert not calls
        with submitted.tracking(pj.root,'300',key='t'):
            submitted.remember('external-id')
        with pytest.raises(ValueError,match='材料'):
            inp.verify()
    inp = production_preflight.Inputs(pj)
    with inp.reading():
        assert inp.submission('300')['task_id']=='external-id'
        inp.verify()
        submitted.clear(pj.root,'300')
        with pytest.raises(ValueError,match='材料'):
            inp.verify()


def test_overlapping_online_checks_share_only_one_success(monkeypatch):
    manager = studio_login.LoginManager()
    manager.user = {'id':'test'}
    manager.local_session = 'demo'
    manager.tokens = {'access_token':'unused'}
    monkeypatch.setattr(manager,'matches',lambda c:c=='cookie')
    checks=[]
    def verify():
        checks.append(1)
        with manager.lock:
            manager._verified_serial += 1
            manager.checked_until = float('inf')
    monkeypatch.setattr(manager,'_verify',verify)
    entrants = Barrier(4)
    @contextmanager
    def synchronized(lock, name):
        entrants.wait(timeout=10)
        with local_timing.timed_lock(lock,name):
            yield
    with monkeypatch.context() as m,ThreadPoolExecutor(4) as pool:
        m.setattr(studio_login,'timed_lock',synchronized)
        list(pool.map(lambda i:manager.require('cookie',force=True),range(4)))
    assert len(checks)==1
    with local_timing.collect() as sample:
        manager.require('cookie',force=True)
    assert len(checks)==2
    assert {'session_wait','session_check'}<=sample['stages_ms'].keys()
