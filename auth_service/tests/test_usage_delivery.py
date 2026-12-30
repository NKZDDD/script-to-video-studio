from uuid import uuid4
import pytest
from studio_auth import billing, quota
from test_admin import env, login
from test_provisioning import client_token, DEVICE, event
from test_quota import adjust
from test_billing import price, balance


@pytest.mark.parametrize('state,expected,spent', [('failed','failed',0),('ready','completed',1)])
def test_relay_settles_once_without_client(env,state,expected,spent):
    c,auth,clock=env
    login(c)
    assert adjust(c,'customer',5).is_success
    assert balance(c,'customer',100000).is_success
    assert price(c,1000).is_success
    job=str(uuid4())
    with auth.store.connect(write=True) as db:
        uid=db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
        quota.reserve(db,uid,'studio',job,clock[0])
        billing.reserve(db,uid,'studio',job,clock[0],('julun','test-model','video',5))
        db.execute("INSERT INTO relay_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (job,uid,'studio','julun','key','rev','field','test-model','video',state,'',clock[0]))
        for _ in range(2):
            billing.relay_result(db,job,state,4500)
        assert tuple(db.execute('SELECT held,spent FROM quota_totals WHERE user_id=?',(uid,)).fetchone())==(0,spent)
        assert db.execute('SELECT state FROM money_attempts WHERE event_id=?',(job,)).fetchone()[0]==expected
    h=client_token(c)
    late=dict(event(),event_id=job,status='failed' if spent else 'completed',sequence=4,output_ms=5000)
    assert c.post('/api/v1/auth/usage',headers=h,json=dict(device_id=DEVICE,events=[late])).is_success
    with auth.store.connect() as db:
        assert tuple(db.execute('SELECT held,spent FROM quota_totals WHERE user_id=?',(uid,)).fetchone())==(0,spent)
        assert db.execute('SELECT state FROM quota_attempts WHERE event_id=?',(job,)).fetchone()[0]==expected


def test_old_atomic_and_new_partial_usage_receipts(env):
    c,auth,_=env
    h=client_token(c)
    first,other=event(),event()
    def send(headers,events):
        return c.post('/api/v1/auth/usage',headers=headers,json=dict(device_id=DEVICE,events=events))
    assert send(h,[first]).is_success
    bad=dict(first,model='changed',sequence=2)
    assert send(h,[other,bad]).status_code==409
    with auth.store.connect() as db:
        assert not db.execute("SELECT 1 FROM usage_reports WHERE event_id=?",(other['event_id'],)).fetchone()
    r=send({**h,'X-Respect-Usage-Results':'1'},[other,bad])
    assert r.json()==dict(ok=True,accepted=[other['event_id']],rejected=[first['event_id']])
