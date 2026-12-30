import json
import pytest
from studio_auth import billing, quota
from test_admin import env, login, post, ORIGIN
from test_provisioning import event
from test_version_stats import seed

URL='/admin/api/reconciliation'


def prepare(auth):
    now=auth.now()-90000
    with auth.store.connect(write=True) as db:
        uid=db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
        quota.write_policy(db,dict(quota.policy(db,uid),base=100))
        db.execute("INSERT INTO money_wallets VALUES(?,?)",(uid,500000))
        db.execute("INSERT INTO money_prices VALUES('','julun','test-model','video',1000)")
        ids=[]
        for name in ('held','confirmed','overcap','dup','dup','duration','old','resumed','new'):
            e=dict(event(),task_id=name,status='completed',key_id='key-1',application='batch',output_ms=4000)
            if name=='overcap':e['output_ms']=15000
            if name=='duration':e['output_ms']=None
            if name=='resumed':e['resumed']=True
            eid=e['event_id']
            ids.append(eid)
            if name not in ('resumed','old'):
                quota.reserve(db,uid,'batch',eid,auth.now() if name=='new' else now)
                billing.reserve(db,uid,'batch',eid,auth.now() if name=='new' else now,('julun','test-model','video',5))
            if name not in ('held','new'):
                db.execute('INSERT INTO usage_reports VALUES(?,?,?,?,?)',(uid,eid,2,json.dumps(e),now))
                quota.reconcile(db,uid,eid)
    seed(auth,uid,'fixture-device')
    return ids


def test_scope_roles_and_review_does_not_change_money(env):
    client,auth,_=env
    assert client.get(URL).status_code==401
    login(client,'customer')
    assert client.get(URL).status_code==403
    assert client.get(URL+'/direct').status_code==403
    login(client)
    ids=prepare(auth)
    data=client.get(URL).json()
    assert data['total']==6 and data['counts']==dict(held=1,quota=1,missing=1,duplicate=2,duration=1,unpriced=1,build=1)
    assert client.get(URL+'?application=studio').json()['total']==1
    assert client.get(URL+'?category=duplicate').json()['total']==2
    assert client.get(URL+'?search='+ids[2]).json()['items']==[]
    assert client.get(URL+'?search='+ids[7]).json()['items']==[]
    assert client.get(URL+'?days=1').json()['total']==1
    groups=client.get(URL+'/direct').json()['groups']
    assert groups==[dict(provider='julun',key_id='key-1',n=6)]
    assert len(client.get(URL+'/direct?provider=julun&key_id=key-1').json()['items'])==6
    body=dict(case_id=data['items'][0]['case_id'],revision=0,status='checked')
    with auth.store.connect() as db:
        before=[tuple(r) for r in db.execute('SELECT * FROM money_attempts')]
    assert post(client,'reconciliation/review',body,csrf='invalid').status_code==403
    assert post(client,'reconciliation/review',body).is_success
    assert post(client,'reconciliation/review',body).status_code==409
    assert client.get(URL+'?review=checked').json()['items'][0]['actor']=='operator'
    with auth.store.connect() as db:
        assert [tuple(r) for r in db.execute('SELECT * FROM money_attempts')]==before
        assert db.execute("SELECT COUNT(*) FROM admin_audit WHERE action='reconciliation_review'").fetchone()[0]==1


def test_reconciliation_page(env):
    pw=pytest.importorskip('playwright.sync_api')
    client,auth,_=env
    login(client)
    prepare(auth)
    requests=[]
    def serve(route):
        req=route.request
        requests.append((req.url,req.post_data))
        headers={'Origin': ORIGIN,'X-CSRF-Token':req.headers.get('x-csrf-token','')}
        if req.post_data:
            headers['content-type']='application/json'
        response=client.request(req.method,req.url,headers=headers,content=req.post_data)
        route.fulfill(status=response.status_code,content_type=response.headers.get('content-type'),body=response.content)
    with pw.sync_playwright() as playwright:
        browser=playwright.chromium.launch()
        page=browser.new_page(viewport=dict(width=1366,height=768))
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.route(ORIGIN+'/**',serve)
        page.goto(ORIGIN+'/admin/')
        page.locator('#reconciliation-open').click(timeout=5000)
        pw.expect(page.locator('#rec-total')).to_contain_text('共 6 条')
        page.locator('#rec-form [name=category]').select_option('duplicate')
        page.locator('#rec-form button').click()
        pw.expect(page.locator('#rec-total')).to_contain_text('共 2 条')
        page.locator('#rec-body select').first.select_option('checked')
        pw.expect(page.locator('#rec-body')).to_contain_text('operator')
        page.locator('#reconciliation [data-mode=direct]').click()
        pw.expect(page.locator('#rec-scope option')).to_have_count(1)
        page.set_input_files('#rec-file',dict(name='test.csv',mimeType='text/csv',
                                buffer=b'task_id\nconfirmed\nonly-upstream-fixture\ndup\n'))
        page.locator('#rec-compare').click()
        pw.expect(page.locator('#rec-body')).to_contain_text('仅上游有')
        assert 'only-upstream-fixture' not in str(requests)
        assert not errors
        page.keyboard.press('Escape')
        pw.expect(page.locator('#reconciliation')).not_to_be_visible()
        browser.close()


def test_quota_only_holds_keep_legacy_timestamps_unknown(env):
    client,auth,_=env
    login(client)
    with auth.store.connect(write=True) as db:
        uid=db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
        quota.write_policy(db,dict(quota.policy(db,uid),base=10))
        for event_id,age in [('stale',90000),('recent',60),('legacy',100000)]:
            quota.reserve(db,uid,'batch',event_id,auth.now()-age)
        db.execute("DELETE FROM quota_opened WHERE event_id='legacy'")
    report=client.get(URL+'?application=batch').json()
    rows={r['event_id']:r for r in report['items']}
    assert set(rows)=={'stale','legacy'}
    assert rows['legacy']['at']==0 and rows['legacy']['codes']==['undated']
    assert set(rows['stale']['codes'])=={'missing','quota'}
    assert client.get(URL+'?application=batch&days=1').json()['total']==1
    with auth.store.connect(write=True) as db:
        quota.settle(db,uid,'batch','stale','failed')
        assert not db.execute("SELECT * FROM quota_opened WHERE event_id='stale'").fetchone()
    assert client.get(URL+'?application=batch').json()['total']==1


def test_key_with_no_receipts_is_available_for_upstream_comparison(env):
    client,auth,_=env
    login(client)
    with auth.store.connect(write=True) as db:
        db.execute("INSERT INTO key_library VALUES('fixture-id','julun','audio-test','secret-config','r',1,?)",
                   (auth.now(),))
    response=client.get(URL+'/direct')
    assert 'secret-config' not in response.text
    assert dict(name='audio-test',key_id='fixture-id',provider='julun',n=0) in response.json()['groups']
    assert client.get(URL+'/direct?provider=julun&key_id=fixture-id').json()==dict(items=[])
