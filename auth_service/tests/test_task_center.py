import gzip
import json
from io import BytesIO

import pytest
from test_admin import env, login, PASSWORD, post
from test_team import assign
from studio_auth import diagnostics as diagnostics


class Bucket:
    bucket = 'private-test-archive'
    location = 'https://test.invalid/private-test-archive/key-fingerprint'

    def __init__(self):
        self.objects = {}
        self.broken = False

    def put(self, key, data):
        self.objects[key] = data

    def get(self, key):
        return b'broken' if self.broken else self.objects[key]


def test_private_bucket_transmits_the_exact_compressed_bytes(monkeypatch):
    import base64
    import secrets
    from botocore.awsrequest import AWSResponse
    from studio_auth.task_archive import PrivateBucket

    key = secrets.token_bytes(32)
    for field, value in {
        'ACCOUNT_ID': secrets.token_hex(16), 'BUCKET': 'private-test-archive',
        'ACCESS_KEY': secrets.token_hex(16), 'SECRET_KEY': secrets.token_hex(32), 'SSEC_HEX': key.hex()
    }.items():
        monkeypatch.setenv('RESPECT_ARCHIVE_' + field, value)
    bucket = PrivateBucket()
    data = gzip.compress(b'archive payload')

    class HTTPBody(BytesIO):
        def stream(self):
            yield self.read()

    def transport(request, **kwargs):
        headers = request.headers
        assert request.url.startswith('https://')
        assert headers['Authorization'].startswith(b'AWS4-HMAC-SHA256 ')
        assert headers['x-amz-server-side-encryption-customer-key'] == base64.b64encode(key)
        if request.method == 'PUT':
            assert request.body.read() == data
            return AWSResponse(request.url, 200, {}, HTTPBody())
        return AWSResponse(request.url, 200, {'content-length': str(len(data))}, HTTPBody(data))

    # before-send bypasses the network after boto3 has serialized and signed the request.
    bucket.client.meta.events.register('before-send.s3', transport)
    bucket.put('archive/check.json.gz', data)
    assert bucket.get('archive/check.json.gz') == data


def test_full_prompt_survives_archive_and_owner_change(env):
    c, auth, clock = env
    archive = c.app.state.archive
    bucket = Bucket()
    archive.attach(bucket)
    for name in ('parent1','parent2','outsider'):
        auth.create_user(name,PASSWORD)
    login(c)
    assign(c,'customer','parent1',history=True)
    tokens = auth.login('customer',PASSWORD,'batch-device-000001','batch','test',application='batch')
    headers = {'Authorization':'Bearer '+tokens['access_token'],'X-Studio-Flavor':'batch'}
    text = '保留原句与换行，<script>。\n' * 240
    event = dict(batch='20261119-123456-123456789abc',idx=1,sequence=1,status='待跑',
                 prompt=text,created=clock[0],model='测试图片',kind='image')

    def send(**changes):
        return c.post('/api/v1/auth/batch-tasks', json=dict(device_id='batch-device-000001',
                      tasks=[dict(event,**changes)]),headers=headers)

    assert send().is_success
    assert send(sequence=3,status='完成').is_success and send().is_success
    assert send(prompt='不同正文').status_code == 409
    assert send(idx=2,created=clock[0]-1).is_success
    login(c,'parent1')
    first = c.get('/admin/api/tasks').json()['items']
    assert len(first)==1 and first[0]['status']=='完成' and 'prompt' not in first[0]
    detail = '/admin/api/tasks/'+str(first[0]['id'])
    assert c.get(detail).json()['prompt']==text
    bucket.broken = True
    with pytest.raises(ValueError):
        archive.archive_page('tasks')
    assert c.get(detail).json()['prompt']==text
    bucket.broken = False
    assert archive.archive_page('tasks')
    with auth.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM batch_tasks WHERE prompt IS NOT NULL').fetchone()[0]==0
    assert c.get(detail).json()['prompt']==text
    assert c.get('/admin/api/archive').status_code==403
    bucket.broken = True
    assert c.get(detail).status_code==503
    bucket.broken = False
    login(c,'outsider')
    assert c.get(detail).status_code==404 and c.get('/admin/api/tasks?account=customer').json()['items']==[]
    login(c)
    assert assign(c,'customer','parent2','parent1',history=True).is_success
    assert c.get(detail).json()['prompt']==text
    login(c,'parent1')
    assert c.get(detail).status_code==404
    login(c,'parent2')
    assert c.get(detail).status_code==404
    login(c,'customer')
    assert c.get(detail).json()['prompt']==text and len(c.get('/admin/api/tasks').json()['items'])==2


def test_legacy_logs_survive_until_readback_and_are_readable_after_cleanup(env):
    c,auth,clock = env
    archive = c.app.state.archive
    bucket = Bucket()
    archive.attach(bucket)
    with auth.store.connect(write=True) as db:
        diagnostics.save(db,None,'historical','server',dict(event_id='abc',at=clock[0],kind='auth',outcome='error'),clock[0])
    clock[0] += 100*86400
    bucket.broken = True
    with pytest.raises(ValueError):
        archive.archive_page('request_diagnostics')
    auth.prune()
    with auth.store.connect() as db:
        assert db.execute('SELECT username FROM request_diagnostics').fetchone()[0]=='historical'
    bucket.broken = False
    assert archive.archive_page('request_diagnostics')
    auth.prune()
    with auth.store.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM request_diagnostics').fetchone()[0]==0
    login(c)
    result = c.get('/admin/api/archive?source=request_diagnostics').json()
    part = result['items'][0]
    logs = c.get('/admin/api/archive/'+part['digest']).json()['records']
    assert logs[0]['username']=='historical' and json.loads(logs[0]['payload'])['event_id']=='abc'
    assert c.get('/admin/api/archive?source=tasks').status_code==422
    login(c,'customer')
    assert c.get('/admin/api/archive/'+part['digest']).status_code==403
    with auth.store.connect(write=True) as db:
        diagnostics.save(db,None,'new-row','server',dict(event_id='def',at=clock[0],kind='auth',outcome='success'),clock[0])
    assert archive.archive_page('request_diagnostics')
    assert any(b'new-row' in gzip.decompress(data) for data in bucket.objects.values())

