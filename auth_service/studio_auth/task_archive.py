"""Verified private R2 segments; SQLite remains the task index and durable staging area."""
import gzip
import hashlib
import json
import os
import re
import threading
from contextlib import closing

from .service import AuthError

LOGS = {
    'request_diagnostics': 'received_at', 'client_reports': 'received_at',
    'provider_probe_results': 'received_at', 'audit': 'at', 'admin_audit': 'at',
}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS archive_cursor(source TEXT PRIMARY KEY, last_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS archive_destination(id INTEGER PRIMARY KEY CHECK(id=1), location TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS archive_segments(
 digest TEXT PRIMARY KEY, source TEXT NOT NULL, first_at INTEGER NOT NULL, last_at INTEGER NOT NULL,
 records INTEGER NOT NULL, bytes INTEGER NOT NULL, verified_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS archive_period ON archive_segments(source,last_at);
CREATE TABLE IF NOT EXISTS task_bindings(
 child_id TEXT PRIMARY KEY REFERENCES team_members(child_id) ON DELETE CASCADE,
 binding TEXT NOT NULL, since INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS batch_tasks(
 id INTEGER PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), batch TEXT NOT NULL, idx INTEGER NOT NULL,
 binding TEXT NOT NULL, created INTEGER NOT NULL, received INTEGER NOT NULL, kind TEXT NOT NULL,
 model TEXT NOT NULL, status TEXT NOT NULL, sequence INTEGER NOT NULL, prompt_hash TEXT NOT NULL,
 prompt TEXT, segment TEXT REFERENCES archive_segments(digest), UNIQUE(user_id,batch,idx));
CREATE INDEX IF NOT EXISTS batch_tasks_user ON batch_tasks(user_id,created DESC,id DESC);
CREATE INDEX IF NOT EXISTS batch_tasks_date ON batch_tasks(created DESC,id DESC);
CREATE INDEX IF NOT EXISTS pending_task_text ON batch_tasks(id) WHERE prompt IS NOT NULL;
'''


def initialize(db):
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO task_bindings SELECT child_id,lower(hex(randomblob(16))),"
               "CASE WHEN usage_from>0 THEN usage_from ELSE CAST(strftime('%s','now') AS INTEGER) END FROM team_members")
    for table in LOGS:
        db.execute('INSERT OR IGNORE INTO archive_cursor VALUES(?,0)', (table,))
        # SQLite may reuse integer IDs after an entire hot table has been pruned.
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS archive_new_{table} AFTER INSERT ON {table}
            WHEN NEW.id <= (SELECT last_id FROM archive_cursor WHERE source='{table}')
            BEGIN UPDATE archive_cursor SET last_id=NEW.id-1 WHERE source='{table}'; END""")


def eligible(table):
    if table not in LOGS:
        raise ValueError('unknown archive source')
    return f"id <= (SELECT last_id FROM archive_cursor WHERE source='{table}')"


def checksum(data):
    return hashlib.sha256(data).hexdigest()


class PrivateBucket:
    def __init__(self):
        import boto3
        from botocore.config import Config
        account = os.environ.get('RESPECT_ARCHIVE_ACCOUNT_ID', '')
        bucket = os.environ.get('RESPECT_ARCHIVE_BUCKET', '')
        key = bytes.fromhex(os.environ.get('RESPECT_ARCHIVE_SSEC_HEX', ''))
        if (not re.fullmatch('[a-f0-9]{32}', account) or len(key) != 32 or
                not re.fullmatch('[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket)):
            raise ValueError('归档配置不完整')
        endpoint = f'https://{account}.r2.cloudflarestorage.com'
        self.bucket = bucket
        self.location = endpoint + '/' + bucket + '/' + checksum(key)
        self.options = dict(Bucket=bucket, SSECustomerAlgorithm='AES256', SSECustomerKey=key)
        self.client = boto3.client('s3', endpoint_url=endpoint, region_name='auto',
                                   aws_access_key_id=os.environ['RESPECT_ARCHIVE_ACCESS_KEY'],
                                   aws_secret_access_key=os.environ['RESPECT_ARCHIVE_SECRET_KEY'],
                                   config=Config(connect_timeout=5, read_timeout=20,
                                                 request_checksum_calculation='when_required',
                                                 retries={'total_max_attempts': 2}, signature_version='s3v4'))

    def put(self, key, data):
        self.client.put_object(Key=key, Body=data, **self.options)

    def get(self, key):
        with closing(self.client.get_object(Key=key, **self.options)['Body']) as stream:
            return stream.read()


class Archive:
    def __init__(self, auth):
        self.auth = auth
        self.bucket = None
        self.error = '待配置私有 R2，记录暂存在服务端'
        self.stop = threading.Event()
        self.thread = None
        if os.environ.get('RESPECT_ARCHIVE_BUCKET'):
            try:
                self.attach(PrivateBucket())
            except Exception as exc:
                self.error = '私有归档配置不可用：' + type(exc).__name__
                return
            self.thread = threading.Thread(target=self.worker, daemon=True, name='task-archive')
            self.thread.start()

    def attach(self, bucket):
        with self.auth.store.connect(write=True) as db:
            public = db.execute('SELECT config FROM r2_settings WHERE id=1').fetchone()
            if public and json.loads(public[0]).get('bucket') == bucket.bucket:
                raise ValueError('请使用独立私有桶')
            db.execute('INSERT OR IGNORE INTO archive_destination VALUES(1,?)', (bucket.location,))
            if db.execute('SELECT location FROM archive_destination').fetchone()[0] != bucket.location:
                if db.execute('SELECT 1 FROM archive_segments LIMIT 1').fetchone():
                    raise ValueError('归档位置或加密密钥与既有记录不一致')
                db.execute('UPDATE archive_destination SET location=? WHERE id=1', (bucket.location,))
        self.bucket = bucket
        self.error = ''

    def read(self, source, digest):
        if not self.bucket:
            raise AuthError(503, 'archive_unavailable', '私有归档尚未连接')
        try:
            raw = self.bucket.get(f'archive/v1/{source}/{digest}.json.gz')
            if checksum(raw) != digest:
                raise ValueError('checksum')
            return json.loads(gzip.decompress(raw))
        except Exception:
            raise AuthError(503, 'archive_read_failed', '暂时无法验证并读取归档，请重试') from None

    def archive_page(self, source):
        with self.auth.store.connect() as db:
            db.execute('BEGIN')
            if source == 'tasks':
                query = db.execute('SELECT id,user_id,batch,idx,created,kind,model,prompt FROM batch_tasks '
                                   'WHERE prompt IS NOT NULL ORDER BY id LIMIT 128')
            else:
                cursor = db.execute('SELECT last_id FROM archive_cursor WHERE source=?', (source,)).fetchone()[0]
                query = db.execute(f'SELECT * FROM {source} WHERE id>? ORDER BY id LIMIT 256', (cursor,))
            records, size = [], 0
            for row in query:
                data = dict(row)
                records.append(data)
                size += len(data.get('prompt') or data.get('payload') or '')
                if size >= 512_000:
                    break
        if not records:
            return False
        raw = gzip.compress(json.dumps(records, ensure_ascii=False, separators=(',', ':')).encode(), mtime=0)
        digest = checksum(raw)
        key = f'archive/v1/{source}/{digest}.json.gz'
        self.bucket.put(key, raw)
        if checksum(self.bucket.get(key)) != digest:
            raise ValueError('归档回读校验失败')
        dates = [r['created' if source == 'tasks' else LOGS[source]] for r in records]
        with self.auth.store.connect(write=True) as db:
            if db.execute('SELECT location FROM archive_destination WHERE id=1').fetchone()[0] != self.bucket.location:
                raise ValueError('归档目的地已变更，暂缓回收本地数据')
            db.execute('INSERT OR IGNORE INTO archive_segments VALUES(?,?,?,?,?,?,?)',
                       (digest, source, min(dates), max(dates), len(records), len(raw), self.auth.now()))
            if source == 'tasks':
                db.executemany('UPDATE batch_tasks SET segment=?,prompt=NULL WHERE id=? AND prompt IS NOT NULL',
                               [(digest, r['id']) for r in records])
            else:
                db.execute('UPDATE archive_cursor SET last_id=? WHERE source=? AND last_id=?',
                           (records[-1]['id'], source, cursor))
        return True

    def worker(self):
        while not self.stop.is_set():
            worked = False
            try:
                for source in ('tasks', *LOGS):
                    if self.stop.is_set():
                        return
                    worked |= self.archive_page(source)
                self.error = ''
            except Exception as exc:
                self.error = 'R2 归档暂缓，待传记录已保留：' + type(exc).__name__
            self.stop.wait(30 if self.error or not worked else .2)

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(4)

