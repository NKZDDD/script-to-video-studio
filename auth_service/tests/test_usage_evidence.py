import csv
import io
import json
import uuid

from test_admin import env, login, PASSWORD
from test_provisioning import DEVICE, event
from studio_auth import usage_evidence


def diagnostic(usage_id, stage, status, hint=''):
    return dict(event_id=str(uuid.uuid4()), at=1800000000, kind='provider', operation=stage,
                outcome='error', duration_ms=200, status=status, category='http' if status else 'timeout',
                production=dict(application='batch', task_index=1, attempt=1, model='test-model',
                                usage_event_id=usage_id, result_state='unknown', reference_count=1,
                                stage=stage, network_mode='system', http_status=status, error_hint=hint))


def test_existing_client_usage_diagnostics_and_export(env):
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'batch', 'test', application='batch')
    headers = {'X-Studio-Flavor':'batch', 'Authorization':'Bearer '+token['access_token']}

    def send(endpoint, rows):
        response = c.post('/api/v1/auth/'+endpoint, headers=headers, json=dict(device_id=DEVICE, events=rows))
        assert response.is_success, response.text

    refused, timed_out, download, incomplete = [dict(event(), status='unknown') for _ in range(4)]
    d = diagnostic(refused['event_id'], 'submit', 400, 'model_missing')
    send('diagnostics', [d, d])  # A retried upload can arrive before usage.
    send('usage', [refused, timed_out, download, incomplete])
    send('diagnostics', [diagnostic(timed_out['event_id'], 'submit', 0),
                         diagnostic(download['event_id'], 'download', 403)])
    login(c)
    path = '/admin/api/users/customer/usage'
    data = c.get(path).json()
    assert data['total'] == 4
    actual = {e['event_id']:(e['status'], e['execution_failed']) for e in data['events']}
    assert actual == {refused['event_id']:('failed', True), timed_out['event_id']:('unknown', True),
                      download['event_id']:('pending', True), incomplete['event_id']:('unknown', False)}
    csv_rows = list(csv.DictReader(io.StringIO(c.get(path+'?export=true').text.lstrip('\ufeff'))))
    row = next(r for r in csv_rows if r['event_id']==refused['event_id'])
    assert (row['status'], row['reported_status'], row['execution_failed']) == ('failed','unknown','True')
    diag = c.get('/admin/api/users/customer/diagnostics', params={'usage_event_id':refused['event_id']}).json()
    assert [(e['usage_status'], e['production']['result_state']) for e in diag['events']] == [('failed','unknown')]
    assert sum(row['execution_failed'] for row in data['summary']) == 3
    assert sum(row['count'] for row in data['summary'] if row['status']=='failed') == 1
    login(c,'customer')
    team = '/admin/api/team/members'
    counts = c.get(team+'?application=batch').json()['self']['models'][0]
    assert (counts['execution_failed'], counts['failed'], counts['unknown'], counts['pending']) == (3,1,2,1)
    assert c.get(team+'?application=studio').json()['self']['models'] == []
    send('usage', [dict(download, sequence=2, status='completed')])
    send('diagnostics', [d])
    counts = c.get(team).json()['self']['models'][0]
    assert (counts['execution_failed'], counts['completed'], counts['pending']) == (2,1,0)


def test_historical_backfill_separation_and_pruning(env):
    _, auth, _ = env
    auth.create_user('another', PASSWORD)
    cases = [('submit',400), ('submit',401), ('submit',408), ('submit',409), ('submit',425),
             ('submit',502), ('query',400), ('references',400), ('submit',400)]
    rows = []
    with auth.store.connect(write=True) as db:
        uid = db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
        other = db.execute("SELECT id FROM users WHERE username='another'").fetchone()[0]
        db.execute('DROP VIEW reconciled_usage')
        db.execute('DROP TABLE batch_usage_errors')  # Previous release.
        for stage, status in cases:
            item = diagnostic(str(uuid.uuid4()), stage, status)
            rows.append(item)
        rows[0]['category'] = 'unknown'  # The wire response alone confirms the submit rejection.
        rows[-1]['application'] = 'studio'
        for item in rows:
            db.execute('INSERT INTO request_diagnostics(user_id,username,source,event_id,at,received_at,kind,'
                       'outcome,request_id,payload) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (uid,'customer','client',item['event_id'],1,1,'provider','error','',json.dumps(item)))
        usage_evidence.initialize(db)
        db.execute('DELETE FROM request_diagnostics')
        usage_evidence.initialize(db)
        rejection = set(row[0] for row in db.execute('SELECT event_id FROM batch_usage_errors WHERE rejected=1'))
        assert rejection == {item['production']['usage_event_id'] for item in rows[:2]}
        assert db.execute('SELECT COUNT(*) FROM batch_usage_errors').fetchone()[0] == 7
        key = rows[0]['production']['usage_event_id']
        # Verify actual query isolation for both colliding accounts and explicit Studio usage.
        for application, expected in [('studio','unknown'), ('batch','failed')]:
            payload = dict(event(), event_id=key, application=application, status='unknown')
            db.execute('INSERT OR REPLACE INTO usage_reports VALUES(?,?,?,?,?)',
                       (uid,key,1,json.dumps(payload),1))
            assert db.execute('SELECT status FROM reconciled_usage WHERE user_id=? AND event_id=?',
                              (uid,key)).fetchone()[0] == expected
        db.execute('UPDATE batch_usage_errors SET user_id=?', (other,))
        assert db.execute('SELECT status FROM reconciled_usage WHERE user_id=? AND event_id=?',
                          (uid,key)).fetchone()[0] == 'unknown'
