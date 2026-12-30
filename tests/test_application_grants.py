from test_admin import env, login, post, PASSWORD
from test_provisioning import DEVICE, event


def sign_in(client, application):
    return client.post('/api/v1/auth/login', headers=headers(application),
                       json=dict(username='customer', password=PASSWORD, device_id=DEVICE))


def headers(application, token=None):
    result = {'X-Studio-Flavor': 'batch' if application == 'batch' else 'all',
              'X-Respect-Application': application}
    if token:
        result['Authorization'] = 'Bearer ' + token['access_token']
    return result


def verify(client, application, token):
    return client.post('/api/v1/auth/verify', headers=headers(application, token), json={'device_id': DEVICE})


def test_legacy_grants_then_restrict_without_evicting_other_app(env):
    client, auth, _ = env
    with auth.store.connect(write=True) as db:
        db.execute('DELETE FROM user_application_access')
    login(client)
    assert client.get('/admin/api/users').json()['users'][0]['applications'] == ['studio', 'batch']
    assert post(client, 'users/customer/settings', {'max_devices': 1}).is_success
    studio = sign_in(client, 'studio').json()
    batch = sign_in(client, 'batch').json()
    assert verify(client, 'studio', studio).is_success and verify(client, 'batch', batch).is_success
    assert verify(client, 'studio', batch).status_code == 403
    wrong_refresh = client.post('/api/v1/auth/refresh', headers=headers('studio'),
                                json={'device_id': DEVICE, 'refresh_token': batch['refresh_token']})
    assert wrong_refresh.status_code == 403
    assert post(client, 'users/customer/settings', {'applications': ['batch']}).is_success
    assert verify(client, 'studio', studio).status_code == 401
    assert sign_in(client, 'studio').json()['error']['code'] == 'application_not_granted'
    assert verify(client, 'batch', batch).is_success
    assert client.get('/admin/api/users?application=studio').json()['total'] == 0
    assert client.get('/admin/api/users?application=batch').json()['total'] == 1
    assert post(client, 'users/customer/settings', {'applications': ['studio','batch']}).is_success
    assert verify(client, 'studio', studio).status_code == 401
    assert sign_in(client, 'studio').is_success


def test_customer_views_follow_permissions_and_usage_attribution(env):
    client, auth, _ = env
    for app in ('studio', 'batch'):
        token = sign_in(client, app).json()
        entry = dict(event(), model=app + '-model', status='completed')
        assert client.post('/api/v1/auth/usage', json={'device_id': DEVICE, 'events': [entry]},
                           headers=headers(app, token)).is_success
    login(client)
    assert post(client, 'users', {'username':'onlybatch','password':PASSWORD,'applications':['batch']}).is_success
    assert post(client, 'users/customer/settings', {'applications': []}).status_code == 422
    for app in ('studio', 'batch'):
        usage = client.get('/admin/api/users/customer/usage', params={'application':app}).json()
        assert [e['application'] for e in usage['events']] == [app]
    assert login(client, 'customer').json()['applications'] == ['studio', 'batch']
    assert len(client.get('/admin/api/team/members').json()['self']['models']) == 2
    for app, other in [('studio','batch'), ('batch','studio')]:
        auth.manage_user('customer', applications=[app])
        assert client.get('/admin/api/me').json()['applications'] == [app]
        view = client.get('/admin/api/team/members').json()
        assert view['application'] == app
        assert [row['model'] for row in view['self']['models']] == [app + '-model']
        assert client.get('/admin/api/team/members', params={'application':other}).status_code == 403
        assert client.get('/admin/api/tasks').status_code == (200 if app == 'batch' else 403)
        assert client.get('/admin/api/users').status_code == 403
        assert post(client,'users/customer/settings',{'applications':['studio','batch']}).status_code == 403


def test_old_session_binds_on_first_use(env):
    client, auth, _ = env
    token = sign_in(client,'batch').json()
    with auth.store.connect(write=True) as db:
        db.execute('DELETE FROM session_applications')
    assert verify(client,'batch',token).is_success
    assert verify(client,'studio',token).status_code == 403
