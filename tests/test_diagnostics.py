import json
import time
import uuid

import pytest

from test_admin import env, login, PASSWORD
from studio_auth import diagnostics as D

DEVICE = 'device-1234567890'


def event(**kw):
    return dict(event_id=str(uuid.uuid4()), at=1800000000, kind='auth', operation='verify',
                outcome='error', duration_ms=15000, category='timeout', **kw)


def flush(c):
    c.app.state.diagnostics.queue.join()


def account(c, **params):
    return c.get('/admin/api/users/customer/diagnostics', params=params)


def test_server_request_correlation_and_no_credentials(env):
    c, auth, _ = env
    rid = str(uuid.uuid4())
    r = c.post('/api/v1/auth/login', headers={'X-Studio-Request-Id':rid},
               json=dict(username='customer', password=PASSWORD, device_id=DEVICE))
    assert r.status_code == 200
    assert r.headers['x-studio-request-id'] == rid
    assert account(c).status_code == 401
    flush(c)
    login(c)
    data = account(c, request_id=rid).json()
    item = data['events'][0]
    assert item['source'] == 'server' and item['identity'] == 'authenticated'
    assert item['status'] == 200 and item['duration_ms'] >= 0
    assert item['operation'] == 'login'
    with auth.store.connect() as db:
        dump = str([tuple(row) for row in db.execute('SELECT * FROM request_diagnostics')])
    for secret in (PASSWORD, r.json()['access_token'], r.json()['refresh_token'], DEVICE):
        assert secret not in dump


def test_failed_login_is_unverified_claim_and_verify_error_has_account(env):
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')['access_token']
    assert c.post('/api/v1/auth/login', json=dict(username='customer',password='wrong',device_id=DEVICE)).status_code == 401
    assert c.post('/api/v1/auth/verify', headers={'Authorization':'Bearer '+token},
                  json={'device_id':'wrong-device-123456'}).status_code == 401
    flush(c)
    login(c)
    data = account(c, outcome='error').json()['events']
    assert len(data) == 2
    assert {e['identity'] for e in data} == {'claimed', 'session'}
    assert {e['auth_reason'] for e in data} == {'invalid_credentials', 'device_mismatch'}
    assert all(e['status'] == 401 for e in data)


def test_expired_verify_and_refresh_still_join_to_correct_account(env):
    c, auth, clock = env
    pair = auth.login('customer', PASSWORD, DEVICE, 'batch', 'test')
    clock[0] = pair['access_expires_at']
    rid = str(uuid.uuid4())
    r = c.post('/api/v1/auth/verify', headers={'Authorization':'Bearer '+pair['access_token'],
        'X-Studio-Request-ID':rid}, json={'device_id':DEVICE})
    assert r.status_code == 401 and r.json()['error']['code'] == 'access_expired'
    rotated = c.post('/api/v1/auth/refresh', json={'device_id':DEVICE, 'refresh_token':pair['refresh_token']}).json()
    item = event(request_id=rid, status=401)
    item.update(operation='verify.access_expired', category='authentication')
    assert c.post('/api/v1/auth/diagnostics', headers={'Authorization':'Bearer '+rotated['access_token']},
                  json={'device_id':DEVICE, 'events':[item]}).json()['accepted'] == [item['event_id']]
    auth.logout(rotated['refresh_token'], DEVICE)
    r = c.post('/api/v1/auth/verify', headers={'Authorization':'Bearer '+rotated['access_token']},
               json={'device_id':DEVICE})
    assert r.status_code == 401 and 'session_revoked' not in r.text
    flush(c)
    login(c)
    joined = account(c, request_id=rid).json()['events']
    assert {e['source'] for e in joined} == {'client','server'}
    assert next(e for e in joined if e['source']=='server')['auth_reason'] == 'access_expired'
    assert 'manual_logout' in {e['auth_reason'] for e in account(c, source='server').json()['events']}


def test_relogin_records_exact_previous_session_and_revocation_time(env):
    c, auth, clock = env
    old = auth.login('customer', PASSWORD, DEVICE, 'batch', 'test')
    clock[0] += 10
    other = auth.login('customer', PASSWORD, 'device-other-12345', 'batch', 'test')
    current = auth.login('customer', PASSWORD, DEVICE, 'batch', 'test')
    auth.manage_user('customer', revoke=True)
    login(c)
    rows = {s['id']:s for s in c.get('/admin/api/users/customer/sessions').json()['sessions']}
    assert rows[old['session_id']]['reason'] == 'same_device_login'
    assert rows[old['session_id']]['revoked_at'] == clock[0]
    assert all(rows[s['session_id']]['reason'] == 'admin_revoked' for s in (other,current))


def test_client_reports_bound_to_authenticated_account_idempotent_and_private(env):
    c, auth, _ = env
    auth.create_user('another', PASSWORD)
    tokens = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')
    headers = {'Authorization':'Bearer '+tokens['access_token']}
    item = event(request_id=str(uuid.uuid4()))
    body = dict(device_id=DEVICE, events=[item])
    assert c.post('/api/v1/auth/diagnostics', json=body).status_code == 401
    assert c.post('/api/v1/auth/diagnostics', json=dict(body, user_id='another'),headers=headers).status_code == 422
    for _ in range(2):
        r = c.post('/api/v1/auth/diagnostics', json=body,headers=headers)
        assert r.json()['accepted'] == [item['event_id']]
    login(c)
    rows = account(c, source='client').json()['events']
    assert len(rows) == 1 and rows[0]['identity'] == 'reported'
    assert rows[0]['duration_ms'] == 15000 and rows[0]['category'] == 'timeout'
    assert c.get('/admin/api/users/another/diagnostics').json()['total'] == 0
    for field, value in [('message','secret'),('host','https://user:secret@example.test/path?key=secret'),
                         ('operation','POST /path?key=secret'),('category','invented')]:
        assert c.post('/api/v1/auth/diagnostics', json=dict(body,events=[dict(item,**{field:value})]),headers=headers).status_code == 422
    assert account(c, source="' OR 1=1--").status_code == 422


def test_retention_and_row_cap(env, monkeypatch):
    c, auth, clock = env
    monkeypatch.setattr(D, 'MAX_ROWS', 3)
    with auth.store.connect(write=True) as db:
        for i in range(6):
            D.save(db, 'test', 'customer', 'client', event(), clock[0]-i)
    from test_task_center import Bucket
    c.app.state.archive.attach(Bucket())
    assert c.app.state.archive.archive_page('request_diagnostics')
    with auth.store.connect(write=True) as db:
        D.prune(db, clock[0])
        assert db.execute('SELECT COUNT(*) FROM request_diagnostics').fetchone()[0] == 3
    clock[0] += D.RETENTION+1
    auth.prune()
    with auth.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM request_diagnostics').fetchone()[0] == 0


def test_log_failure_does_not_break_requests_and_admin_reports_gap(env, monkeypatch):
    c, auth, _ = env
    def fail(*args):
        raise OSError('no disk')
    monkeypatch.setattr(D, 'save', fail)
    r = c.post('/api/v1/auth/login', json=dict(username='customer',password=PASSWORD,device_id=DEVICE))
    assert r.status_code == 200
    flush(c)
    login(c)
    data = account(c).json()
    assert data['server_recording_error'] and data['server_dropped_since_start'] == 1
    assert c.get('/admin/diagnostics.js').status_code == 200


def test_body_limits_and_telemetry_does_not_generate_more_request_logs(env):
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')['access_token']
    r = c.post('/api/v1/auth/diagnostics',headers={'Authorization':'Bearer '+token},
               json=dict(device_id=DEVICE,events=[event() for _ in range(21)]))
    assert r.status_code == 422
    flush(c)
    login(c)
    assert account(c, source='server').json()['total'] == 0


def test_batch_production_correlation_filters_dedup_and_private_fields(env):
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')['access_token']
    headers = {'Authorization':'Bearer '+token}
    production = dict(application='batch', batch_id='20261107-172155-abcd', task_index=1, attempt=1,
        provider='valeclouds', model='midjourney-v8.2', key_id='key-1', key_name='NY-vale',
        usage_event_id=str(uuid.uuid4()), result_state='failed', reference_count=3,
        stage='submit', network_mode='system', error_hint='single_reference_only',
        upstream_request_id='202611070921550092353688268d9d6VZd1Vf4G')
    item = event(production=production, status=400)
    item.update(kind='provider', operation='submit', category='http')
    body = dict(device_id=DEVICE, events=[item])
    for _ in range(2):
        r = c.post('/api/v1/auth/diagnostics', json=body, headers=headers)
        assert r.status_code == 200, r.text
    login(c)
    data = account(c, kind='provider', upstream_request_id=production['upstream_request_id']).json()
    assert data['total'] == 1 and data['events'][0]['production']['model'] == 'midjourney-v8.2'
    assert account(c, usage_event_id=production['usage_event_id']).json()['total'] == 1
    assert account(c, usage_event_id=str(uuid.uuid4())).json()['total'] == 0
    assert account(c, upstream_request_id="' OR 1=1--").status_code == 422
    for key,value in [('model','sk-LEAK'),('key_name','https://private.invalid'),('prompt','must not upload'),
                       ('message','raw response'),('network_mode','http://proxy.invalid:80')]:
        bad = dict(body, events=[dict(item, production=dict(production, **{key:value}))])
        assert c.post('/api/v1/auth/diagnostics', json=bad, headers=headers).status_code == 422
    assert DEVICE not in json.dumps(data)


def test_batch_wire_payload_reaches_real_server(env, tmp_path):
    """Exercise the Batch emitter and actual auth endpoint in separate import namespaces."""
    import subprocess
    import sys
    from pathlib import Path
    batch_root = Path(__file__).resolve().parents[3] / 'respect_batch'
    if not batch_root.is_dir():
        pytest.skip('Batch repository required for cross-client integration')
    script = r'''
import json,sys,uuid
from types import SimpleNamespace as N
sys.path.insert(0,sys.argv[1])
from core import paths, production_diagnostics as D
from core.apiutil import HttpSession
import requests
paths.set_data_dir(sys.argv[2])
run=N(id='20261107-test-abcd',cfg={'_usage':{'owner':'test-owner','key_id':'key-1','key_name':'NY-vale'}})
task=N(idx=1,attempts=1,provider='valeclouds',model='midjourney-v8.2',usage=None,refs=['not-reported'])
def reject(*args,**kw):
    r=requests.Response();r.status_code=400
    r._content=b'{"error":{"message":"Midjourney V8.2 image-to-image accepts one reference; Blend is not enabled (request id: 202611070921550092353688268d9d6VZd1Vf4G)"}}'
    return r
requests.request=reject
try:
    with D.attempt(run,task):
        task.usage={'event_id':str(uuid.uuid4()),'status':'failed'}
        HttpSession('sk-NEVER-UPLOAD','https://private.invalid').request('POST','/v1/images/edits',json_body={'model':task.model,'prompt':'NEVER-UPLOAD-PROMPT'},retries=1,submit=True)
except Exception:pass
with D.connection() as db:
    print(json.dumps([json.loads(r[0]) for r in db.execute('SELECT payload FROM events')]))
'''
    child = subprocess.run([sys.executable, '-X', 'utf8', '-c', script, str(batch_root), str(tmp_path/'batch')],
                           capture_output=True, encoding='utf-8', timeout=30)
    assert child.returncode == 0, child.stderr
    events = json.loads(child.stdout)
    assert len(events) == 1
    assert 'NEVER-UPLOAD' not in child.stdout and 'private.invalid' not in child.stdout
    c, auth, _ = env
    token = auth.login('customer', PASSWORD, DEVICE, 'test', 'test')['access_token']
    response = c.post('/api/v1/auth/diagnostics', headers={'Authorization':'Bearer '+token},
                      json=dict(device_id=DEVICE,events=events))
    assert response.status_code == 200, response.text
    login(c)
    result = account(c, usage_event_id=events[0]['production']['usage_event_id']).json()['events'][0]
    assert result['production']['error_hint'] == 'single_reference_only'
    assert result['status'] == 400 and result['production']['model'] == 'midjourney-v8.2'


def test_diagnostics_page_filters_escapes_and_ignores_closed_results():
    from pathlib import Path
    import shutil
    import subprocess
    if not shutil.which('node'):
        pytest.skip('Node.js required for browser logic test')
    script = r'''
const assert=require('node:assert/strict');
const elements=new Map();let listener,dialog,requests=[],deferred;
function element(id){if(!elements.has(id))elements.set(id,{innerHTML:'',textContent:'',open:false,
 reset(){this.fields={hours:'24',source:'',outcome:'',kind:'',request_id:''};},
 replaceChildren(){this.innerHTML='';},showModal(){this.open=true;},close(){this.open=false;this.onclose?.();},
 querySelector:element,addEventListener(type,fn){listener=fn;}});return elements.get(id);}
const adminApplication='batch',appNames={batch:'批量创作'};
global.document={createElement(){dialog=element('dialog');return dialog;},body:{append(){}},querySelector:element};
global.FormData=class{constructor(form){this.fields=form.fields;}*[Symbol.iterator](){yield* Object.entries(this.fields);}};
global.rows=[{username:'customer'}];global.esc=v=>String(v??'').replaceAll('<','&lt;').replaceAll('>','&gt;');
global.date=v=>'time-'+v;
global.api=async path=>{requests.push(path);if(deferred)return await new Promise(r=>deferred=r);
 return {total:51,events:[{at:1,received_at:2,source:'client',kind:'llm',operation:'<script>',duration_ms:15000,
 outcome:'error',category:'timeout',status:0,request_id:'<img>',device:'<svg>',version:'test',
 production:{model:'<img-model>',key_name:'NY-vale',stage:'submit',result_state:'unknown',
 error_hint:'proxy_connection',usage_event_id:'usage-test',upstream_request_id:'supplier-test'}}]};};
'''
    script += (Path(__file__).resolve().parents[1]/'studio_auth/web/diagnostics.js').read_text(encoding='utf-8')
    script += r'''
(async()=>{
 const tick=()=>new Promise(r=>setImmediate(r));let stopped=false;
 listener({target:{closest:()=>({dataset:{index:'0'}})},stopImmediatePropagation(){stopped=true;}});
 await tick();assert(stopped&&dialog.open);assert(requests[0].startsWith('users/customer/diagnostics?'));assert(requests[0].includes('application=batch'));
 assert(element('#diagnostics-rows').innerHTML.includes('&lt;script&gt;'));
 assert(!element('#diagnostics-rows').innerHTML.includes('<script>'));
 assert(element('#diagnostics-rows').innerHTML.includes('&lt;img-model&gt;'));
 assert(element('#diagnostics-rows').innerHTML.includes('结果待确认'));
 assert(element('#diagnostics-rows').innerHTML.includes('代理连接中断'));
 assert(element('#diagnostics-rows').innerHTML.includes('supplier-test'));
 assert(element('#diagnostics-count').textContent.includes('51'));
 element('#diagnostics-next').onclick();await tick();assert(requests.at(-1).includes('page=2'));
 const form=element('#diagnostics-filter');form.fields.outcome='error';form.onsubmit({preventDefault(){}});
 await tick();assert(requests.at(-1).includes('outcome=error')&&requests.at(-1).includes('page=1'));
 deferred=true;form.onsubmit({preventDefault(){}});await tick();dialog.close();
 deferred({total:0,events:[]});await tick();assert.equal(element('#diagnostics-rows').innerHTML,'');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    result = subprocess.run(['node','-'],input=script,text=True,encoding='utf-8',capture_output=True,timeout=20)
    assert result.returncode == 0, result.stderr
