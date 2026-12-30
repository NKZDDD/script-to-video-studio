from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from studio_auth import quota
from studio_auth.service import AuthError
from test_admin import PASSWORD, env, login, post
from test_provisioning import DEVICE, client_token, event, verify
from test_team import assign


def info(client, name):
    response = client.get('/admin/api/quotas/' + name)
    assert response.is_success, response.text
    return response.json()


def adjust(client, name, amount, mode='manual', action='set', version=None):
    return post(client, 'quotas/' + name, dict(action=action, amount=amount, mode=mode,
                version=version or info(client, name)['version']))


def test_exclusive_share_admin_and_parent_permissions(env):
    c, a, _ = env
    for name in ('parent', 'sibling', 'other'):
        a.create_user(name, PASSWORD)
    login(c)
    assert assign(c, 'customer', 'parent').is_success and assign(c, 'sibling', 'parent').is_success
    assert adjust(c, 'parent', 10).is_success
    login(c, 'parent')
    assert not info(c, 'parent')['editable']
    assert adjust(c, 'parent', 11).status_code == 404
    assert c.get('/admin/api/quotas/other').status_code == 404
    assert adjust(c, 'customer', 6).is_success
    assert info(c, 'parent')['remaining'] == 4
    assert adjust(c, 'sibling', 5).status_code == 409
    snap = info(c, 'sibling')
    assert adjust(c, 'sibling', 2, version=snap['version']).is_success
    assert adjust(c, 'sibling', 2, action='add', version=snap['version']).status_code == 409
    assert info(c, 'parent')['remaining'] == 2
    assert adjust(c, 'customer', None).status_code == 422
    login(c, 'customer')
    assert info(c, 'customer')['remaining'] == 6
    assert 'group_capacity' not in info(c, 'customer')
    assert c.get('/admin/api/quotas/sibling').status_code == 404
    assert adjust(c, 'customer', 12).status_code == 404


def test_team_quota_table_uses_final_amount_and_group_reset(env):
    c, auth, clock = env
    clock[0] = (quota.day_number(clock[0])+1)*86400-8*3600-30
    for name in ('parent', 'sibling', 'outside'):
        auth.create_user(name, PASSWORD)
    login(c)
    for name in ('customer', 'sibling'):
        assert assign(c, name, 'parent').is_success
    assert adjust(c, 'parent', 100, mode='daily').is_success
    assert adjust(c, 'customer', 30, mode='daily').is_success
    assert adjust(c, 'customer', 5, mode='daily', action='add').is_success
    assert adjust(c, 'parent', 50, mode='daily', action='add').is_success
    login(c, 'parent')
    def dashboard():
        response = c.get('/admin/api/team/members?days=7&application=batch')
        assert response.is_success, response.text
        return response.json()
    page = dashboard()
    group = page['quota']
    assert group['group_capacity'] == 150 and group['free'] == 115 and group['allocatable'] == 70
    assert [r['username'] for r in page['members']] == ['customer', 'sibling']
    assert page['members'][0]['quota'] == {'base':30,'extra':5,'remaining':35}
    assert adjust(c, 'customer', 50, mode='daily', version=group['version']).is_success
    assert adjust(c, 'sibling', 1, mode='daily', version=group['version']).status_code == 409
    assert dashboard()['quota']['free'] == 95 and dashboard()['quota']['allocatable'] == 50
    clock[0] = group['next_reset_at']
    assert clock[0] % 86400 == 16 * 3600
    assert dashboard()['quota']['free'] == 50
    assert dashboard()['members'][0]['quota'] == {'base':50,'extra':0,'remaining':50}
    login(c, 'customer')
    page = dashboard()
    assert page['members'] == [] and 'group_capacity' not in page['quota'] and 'version' not in page['quota']
    assert page['self']['quota']['remaining'] == 50
    login(c, 'outside')
    page = dashboard()
    assert page['quota']['next_reset_at'] is None and page['self']['quota']['remaining'] is None


def test_reserve_report_retry_and_late_completion(env):
    c, a, clock = env
    login(c)
    assert info(c, 'customer')['remaining'] is None
    assert adjust(c, 'customer', 1, mode='daily').is_success
    h = client_token(c)
    assert verify(c, h).status_code == 426
    assert verify(c, {**h, 'X-Respect-Quota':'1'}).json()['quota_protocol'] == 1
    one = event()
    def reserve(e):
        return c.post('/api/v1/auth/quota/reserve', headers=h, json=dict(device_id=DEVICE, event_id=e['event_id']))
    def report(e, seq, status):
        r = c.post('/api/v1/auth/usage', headers=h, json=dict(device_id=DEVICE, events=[dict(e, sequence=seq, status=status)]))
        assert r.is_success, r.text
    cancelled = event()
    report(cancelled, 2, 'failed')
    assert reserve(cancelled).status_code == 409
    assert info(c, 'customer')['held'] == 0
    assert reserve(one).is_success and reserve(one).is_success
    assert info(c, 'customer')['held'] == 1
    assert reserve(event()).status_code == 409
    report(one, 2, 'unknown')
    assert info(c, 'customer')['remaining'] == 0
    report(one, 3, 'failed')
    report(one, 2, 'unknown')
    assert info(c, 'customer')['remaining'] == 1
    assert reserve(one).status_code == 409
    late = event()
    assert reserve(late).is_success
    assert adjust(c, 'customer', 2, mode='daily', action='add').is_success
    assert info(c, 'customer')['remaining'] == 2
    # Beijing midnight, not UTC midnight; query the ledger without an expired browser cookie.
    uid = a.verify(h['Authorization'][7:], DEVICE)['user']['id']
    midnight = (quota.day_number(clock[0])+1)*86400 - 8*3600
    with a.store.connect() as db:
        assert quota.balance(db, uid, midnight-1)['remaining'] == 2
        assert quota.balance(db, uid, midnight)['remaining'] == 1
    clock[0] = midnight
    h = client_token(c)
    report(late, 4, 'completed')
    login(c)
    result = info(c, 'customer')
    assert (result['spent'], result['held'], result['remaining']) == (0, 0, 1)


def test_two_clients_racing_for_last_slot_and_reassignment(env):
    c, a, clock = env
    login(c)
    a.create_user('parent', PASSWORD)
    a.create_user('other', PASSWORD)
    assert assign(c, 'customer', 'parent').is_success
    assert adjust(c, 'parent', 2).is_success
    assert adjust(c, 'customer', 1).is_success
    with a.store.connect() as db:
        uid = db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
    barrier = Barrier(2)
    def submit(app):
        barrier.wait()
        try:
            with a.store.connect(write=True) as db:
                quota.reserve(db, uid, app, str(uuid4()), clock[0])
            return True
        except AuthError as e:
            assert e.code == 'quota_exhausted'
            return False
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, ('batch','studio'))) == [False, True]
    assert info(c, 'parent')['remaining'] == 1
    assert adjust(c, 'customer', 1, action='add').is_success
    assert info(c, 'parent')['remaining'] == 0
    assert assign(c, 'customer', 'other', 'parent').is_success
    assert info(c, 'parent')['remaining'] == 1  # Only the unspent share returns.
    assert info(c, 'customer')['remaining'] is None
    assert adjust(c, 'customer', 0).is_success
    assert info(c, 'customer')['remaining'] == 0


def test_manual_add_persists_and_csrf_is_enforced(env):
    c, a, clock = env
    login(c)
    assert adjust(c, 'customer', 0).is_success
    version = info(c, 'customer')['version']
    body = dict(version=version, mode='manual', action='add', amount=3)
    assert post(c, 'quotas/customer', body, csrf='bad').status_code == 403
    assert post(c, 'quotas/customer', body).is_success
    assert post(c, 'quotas/customer', body).status_code == 409
    clock[0] += 86400
    login(c)
    assert info(c, 'customer')['remaining'] == 3


def test_batch_diagnostics_release_clear_submit_rejection_only(env):
    from test_usage_evidence import diagnostic
    c, auth, _ = env
    login(c)
    assert adjust(c, 'customer', 1).is_success
    token = auth.login('customer', PASSWORD, DEVICE, 'batch', 'test', application='batch')
    headers = {'X-Studio-Flavor':'batch', 'Authorization':'Bearer '+token['access_token']}
    def send(action, **fields):
        r = c.post('/api/v1/auth/'+action, json=dict(device_id=DEVICE, **fields), headers=headers)
        assert r.is_success, r.text
    e = dict(event(), status='unknown')
    send('quota/reserve', event_id=e['event_id'])
    send('usage', events=[e])
    send('diagnostics', events=[diagnostic(e['event_id'], 'submit', 502)])
    assert info(c, 'customer')['held'] == 1
    send('diagnostics', events=[diagnostic(e['event_id'], 'submit', 400)])
    assert info(c, 'customer')['remaining'] == 1
