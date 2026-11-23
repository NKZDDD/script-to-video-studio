from datetime import datetime

from test_admin import env, login, post, PASSWORD, ORIGIN
from test_provisioning import event


def assign(c, child, parent, previous='', history=False):
    return post(c, 'users/'+child+'/owner', dict(owner=parent, previous_owner=previous, include_history=history))


def test_common_login_and_ownership_boundaries(env):
    c, auth, _ = env
    for name in ('parent1', 'parent2', 'childtwo', 'outsider'):
        auth.create_user(name, PASSWORD)
    assert login(c).json()['role'] == 'admin'
    assert assign(c, 'customer', 'parent1').is_success
    assert assign(c, 'parent1', 'parent1').status_code == 409
    assert assign(c, 'parent1', 'parent2').status_code == 409
    assert assign(c, 'childtwo', 'customer').status_code == 409
    assert assign(c, 'childtwo', 'parent2').is_success
    assert assign(c, 'customer', 'parent2').status_code == 409
    assert login(c, 'parent1').json()['role'] == 'user'
    assert c.get('/admin/api/me').json()['username'] == 'parent1'
    data = c.get('/admin/api/team/members').json()
    assert data['self']['username'] == 'parent1'
    assert [r['username'] for r in data['members']] == ['customer']
    assert 'parent2' not in str(data) and 'outsider' not in str(data)
    for path in ('users', 'keys', 'releases', 'storage', 'users/outsider/usage', 'users/customer/owner'):
        assert c.get('/admin/api/'+path).status_code == 403
    assert post(c,'users',dict(username='nope',password=PASSWORD)).status_code == 403
    assert assign(c, 'outsider', 'parent1').status_code == 403
    for target in ('outsider', 'childtwo', 'parent1'):
        assert post(c,'team/members/'+target+'/disable').status_code == 404
    assert login(c, 'customer').is_success
    data = c.get('/admin/api/team/members').json()
    assert data['self']['username']=='customer' and data['members']==[]
    assert post(c, 'team/members/parent1/disable').status_code == 404


def test_disable_revokes_both_clients_and_web_and_requires_ownership(env):
    c, auth, _ = env
    auth.create_user('parent1', PASSWORD)
    login(c)
    assert assign(c,'customer','parent1').is_success
    device_tokens = []
    for device in ('studio-device-000001','batch-device-000001'):
        tokens = auth.login('customer',PASSWORD,device,device,'test')
        device_tokens.append((device,tokens))
    login(c,'customer')
    from studio_auth.admin import COOKIE
    child_cookie = c.cookies.get(COOKIE)
    c.cookies.clear()  # Keep the child's independent browser session alive.
    login(c,'parent1')
    path = 'team/members/customer/disable'
    assert post(c,path,csrf='bad').status_code == 403
    assert c.post('/admin/api/'+path,json={},headers={'Origin':'https://elsewhere.test'}).status_code == 403
    assert post(c,path).is_success and post(c,path).is_success
    for device,tokens in device_tokens:
        assert c.post('/api/v1/auth/verify',json={'device_id':device},headers={'Authorization':'Bearer '+tokens['access_token']}).status_code==401
        assert c.post('/api/v1/auth/refresh',json={'device_id':device,'refresh_token':tokens['refresh_token']}).status_code==401
    assert c.get('/admin/api/me',headers={'Cookie':COOKIE+'='+child_cookie}).status_code==401
    assert post(c,'users/customer/settings',{'enabled':True}).status_code==403
    assert login(c,'customer').status_code==403
    with auth.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM admin_audit WHERE administrator='team:parent1' AND action='disable_child' AND target='customer'").fetchone()[0]==1
    login(c)
    assert post(c,'users/customer/settings',{'enabled':True}).is_success
    assert login(c,'customer').is_success


def test_usage_scope_history_reassignment_and_retries(env):
    c, auth, clock = env
    for name in ('parent1','parent2'):
        auth.create_user(name,PASSWORD)
    device = 'batch-device-000001'
    def submit(user, statuses, resumed=False):
        tokens = auth.login(user,PASSWORD,device,device,'test')
        e = dict(event(), started_at=clock[0], resumed=resumed)
        for seq,status in enumerate(statuses,1):
            reply=c.post('/api/v1/auth/usage',headers={'Authorization':'Bearer '+tokens['access_token']},
                         json={'device_id':device,'events':[dict(e,status=status,sequence=seq)]})
            assert reply.is_success
    submit('customer',['failed'])
    clock[0]+=100
    login(c)
    assert assign(c,'customer','parent1').is_success
    submit('customer',['attempted','completed'])
    submit('customer',['completed'], resumed=True)
    submit('parent1',['unknown'])
    login(c,'parent1')
    d = c.get('/admin/api/team/members').json()
    assert d['self']['models'][0]['unknown']==1
    m = d['members'][0]['models']
    assert m==[dict(model='test-model',kind='video',completed=1,failed=0,pending=0,unknown=0,execution_failed=0)]
    assert 'task_id' not in str(d) and 'key_id' not in str(d)
    clock[0]+=8*86400
    login(c,'parent1')
    assert c.get('/admin/api/team/members?days=7').json()['members'][0]['models']==[]
    login(c)
    assert assign(c,'customer','parent2',previous='parent1',history=True).is_success
    login(c,'parent1')
    assert c.get('/admin/api/team/members').json()['members']==[]
    assert post(c,'team/members/customer/disable').status_code==404
    login(c,'parent2')
    x=c.get('/admin/api/team/members').json()['members'][0]['models'][0]
    assert (x['completed'],x['failed'])==(1,1)


def test_usage_calendar_range_includes_last_day_and_respects_child_visibility(env):
    client, auth, clock = env
    midnight = int(datetime.fromisoformat('2027-01-01T00:00:00+08:00').timestamp())
    clock[0] = midnight + 12
    auth.create_user('parent1', PASSWORD)
    login(client)
    assert assign(client, 'customer', 'parent1').is_success
    for name in ('customer', 'parent1'):
        device = 'calendar-test-device-001'
        token = auth.login(name, PASSWORD, device, 'test', 'test')['access_token']
        events = [dict(event(), started_at=midnight+i, updated_at=midnight+i, status='completed')
                  for i in (-1, 0, 12, 86399, 86400)]
        assert client.post('/api/v1/auth/usage', headers={'Authorization':'Bearer '+token},
                           json={'device_id':device, 'events':events}).is_success
    login(client, 'parent1')
    def fetch(**params):
        return client.get('/admin/api/team/members', params=params)
    def counts(result):
        return tuple(sum(m['completed'] for m in a['models']) for a in (result['self'], result['members'][0]))
    today = fetch(period='today').json()
    assert today['date_range'] == {'start':'2027-01-01', 'end':'2027-01-01'}
    assert counts(today) == (3, 2)
    for period, start in [('last7','2026-12-26'), ('last30','2026-12-03')]:
        result = fetch(period=period).json()
        assert result['date_range'] == {'start':start, 'end':'2027-01-01'}
        assert counts(result) == (4, 2)
    span = fetch(period='custom', start_date='2027-01-01', end_date='2027-01-02').json()
    assert counts(span) == (4, 3) and span['quota'] == today['quota']
    assert counts(fetch(period='all').json()) == counts(fetch().json()) == (5, 3)
    for dates in ({'start_date':'2027-01-01'}, {'end_date':'2027-01-01'},
                  {'start_date':'2027-01-02','end_date':'2027-01-01'},
                  {'start_date':'2027-02-30','end_date':'2027-03-01'}):
        assert fetch(period='custom', **dates).status_code == 422


def test_password_reset_and_expiry_apply_to_portal(env):
    c, auth, clock = env
    login(c,'customer')
    auth.manage_user('customer',password='replacement-password-1234')
    assert c.get('/admin/api/me').status_code==401
    assert login(c,'customer','replacement-password-1234').is_success
    auth.manage_user('customer',expires_at=clock[0])
    assert c.get('/admin/api/team/members').status_code==403


def test_colliding_admin_and_customer_names_do_not_grant_admin_role(env):
    c, auth, _ = env
    auth.create_user('operator','separate-customer-password')
    assert login(c,'operator','separate-customer-password').json()['role']=='user'
    assert c.get('/admin/api/users').status_code==403
    assert login(c,'operator',PASSWORD).json()['role']=='admin'
    assert c.get('/admin/api/users').is_success
