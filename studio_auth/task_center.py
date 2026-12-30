"""Account-scoped batch task history and administrator-only log archives."""
from typing import Literal

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field

from .admin import Body, WEB, browser_session, current
from .releases import require_client
from .service import AuthError, request_application, require_application
from .task_archive import LOGS, checksum

router = APIRouter()


class TaskRecord(Body):
    batch: str = Field(pattern=r'^[0-9]{8}-[0-9]{6}-[a-f0-9]{12}$')
    idx: int = Field(ge=1, le=10000000)
    created: int = Field(ge=0, le=4102444800)
    kind: Literal['image', 'video']
    model: str = Field(min_length=1, max_length=1024)
    prompt: str = Field(min_length=1, max_length=8*1024*1024)
    status: Literal['待跑', '进行中', '完成', '失败', '未发', '跳过', '待取回']
    sequence: int = Field(ge=1, le=2147483647)


class Delivery(Body):
    device_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{16,128}$')
    tasks: list[TaskRecord] = Field(min_length=1, max_length=64)


@router.post('/api/v1/auth/batch-tasks')
def receive(body: Delivery, request: Request, authorization: str = Header(default='', max_length=256)):
    auth = request.app.state.auth
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != 'bearer':
        raise AuthError(401, 'invalid_session', '请先登录')
    require_client(request)
    if request.headers.get('x-studio-flavor') != 'batch':
        raise AuthError(403, 'batch_required', '请使用在线授权批量版')
    uid = auth.verify(parts[1], body.device_id, request_application(request))['user']['id']
    auth.rate([('batch-tasks:' + uid, 3000)])
    now = auth.now()
    with auth.store.connect(write=True) as db:
        link = db.execute('SELECT binding,since FROM task_bindings WHERE child_id=?', (uid,)).fetchone()
        for row in body.tasks:
            sha = checksum(row.prompt.encode())
            previous = db.execute('SELECT id,prompt_hash,kind,model,created,sequence,status FROM batch_tasks '
                                  'WHERE user_id=? AND batch=? AND idx=?',
                                  (uid, row.batch, row.idx)).fetchone()
            if previous:
                if (previous['prompt_hash'],previous['kind'],previous['model'],previous['created']) != (
                        sha,row.kind,row.model,row.created):
                    raise AuthError(409, 'task_conflict', '同一任务编号的内容不同')
                if previous['sequence'] == row.sequence and previous['status'] != row.status:
                    raise AuthError(409, 'task_conflict', '同一任务序号的状态不同')
                db.execute('UPDATE batch_tasks SET sequence=?,status=? WHERE id=? AND sequence<?',
                           (row.sequence, row.status, previous['id'], row.sequence))
            else:
                binding = link['binding'] if link and min(now,row.created) >= link['since'] else ''
                db.execute('INSERT INTO batch_tasks(user_id,batch,idx,binding,created,received,kind,model,status,'
                           'sequence,prompt_hash,prompt) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                           (uid,row.batch,row.idx,binding,row.created,now,row.kind,row.model,row.status,row.sequence,sha,row.prompt))
    return {'accepted': [[r.batch,r.idx,r.sequence] for r in body.tasks]}


def scope(request, db):
    role, user, _ = browser_session(request, db)
    if role == 'admin':
        return '1=1', []
    require_application(db, user['id'], 'batch')
    return ('(t.user_id=? OR EXISTS (SELECT 1 FROM team_members m JOIN task_bindings b ON b.child_id=m.child_id '
            'WHERE m.owner_id=? AND m.child_id=t.user_id AND b.binding=t.binding))', [user['id'], user['id']])


@router.get('/admin/api/tasks')
def tasks(request: Request, account: str = Query('',max_length=64), batch: str = Query('',max_length=64),
          start: int = Query(0,ge=0), end: int = Query(4102444800,ge=0), before: int = Query(0,ge=0)):
    with request.app.state.auth.store.connect() as db:
        db.execute('BEGIN')
        where,args = scope(request, db)
        for value, clause in [(account,'u.username=?'),(batch,'t.batch=?'),(before,'t.id<?')]:
            if value:
                where += ' AND ' + clause
                args.append(value)
        rows = db.execute('SELECT t.id,u.username,t.batch,t.idx,t.created,t.kind,t.model,t.status FROM batch_tasks t '
                          'JOIN users u ON u.id=t.user_id WHERE '+where+' AND t.created BETWEEN ? AND ? '
                          'ORDER BY t.id DESC LIMIT 51', args+[start,end]).fetchall()
    return {'items':[dict(r) for r in rows[:50]], 'more':len(rows)>50}


@router.get('/admin/api/tasks/{task_id}')
def detail(task_id: int, request: Request):
    auth = request.app.state.auth

    def visible():
        with auth.store.connect() as db:
            db.execute('BEGIN')
            where,args = scope(request, db)
            row = db.execute('SELECT t.id,t.prompt,t.prompt_hash,t.segment FROM batch_tasks t WHERE t.id=? AND '+where,
                             [task_id,*args]).fetchone()
            if not row:
                raise AuthError(404, 'task_missing', '任务不存在或当前无权查看')
            return row

    row = visible()
    if row['prompt'] is not None:
        return {'prompt':row['prompt']}
    records = request.app.state.archive.read('tasks',row['segment'])
    for item in records:
        if item['id'] == task_id and checksum(item['prompt'].encode()) == row['prompt_hash']:
            visible()  # A slow R2 read may span reassignment or logout.
            return {'prompt':item['prompt']}
    raise AuthError(503, 'archive_incomplete', '归档中未找到匹配的任务正文')


@router.get('/admin/task-center.js')
def javascript():
    return FileResponse(WEB/'task-center.js', media_type='text/javascript')


@router.get('/admin/api/archive')
def history(request: Request, source: str = '', page: int = Query(1,ge=1), start: int = Query(0,ge=0),
            end: int = Query(4102444800,ge=0)):
    current(request)
    if source and source not in LOGS:
        raise AuthError(422,'invalid_source','日志类型无效')
    archive = request.app.state.archive
    with request.app.state.auth.store.connect() as db:
        rows = db.execute("SELECT * FROM archive_segments WHERE source<>'tasks' AND (?='' OR source=?) "
                          'AND first_at<=? AND last_at>=? ORDER BY verified_at DESC,rowid DESC LIMIT 26 OFFSET ?',
                          (source,source,end,start,(page-1)*25)).fetchall()
        pending = db.execute('SELECT count(*) FROM batch_tasks WHERE prompt IS NOT NULL').fetchone()[0]
        verified = db.execute('SELECT MAX(verified_at) FROM archive_segments').fetchone()[0]
    return {'items':[dict(r) for r in rows[:25]], 'more':len(rows)>25, 'error':archive.error,
            'pending_tasks':pending, 'last_verified':verified}


@router.get('/admin/api/archive/{digest}')
def archived_log(digest: str, request: Request):
    current(request)
    with request.app.state.auth.store.connect() as db:
        row = db.execute('SELECT source FROM archive_segments WHERE digest=?',(digest,)).fetchone()
    if not row or row['source'] not in LOGS:
        raise AuthError(404,'missing_archive','日志归档不存在')
    records = request.app.state.archive.read(row['source'],digest)
    current(request)
    return {'source':row['source'], 'records':records}

