from typing import Literal

from fastapi import APIRouter, Header, Request
from fastapi.responses import FileResponse
from pydantic import Field

from . import quota
from .admin import Body, WEB, browser_session, target_name
from .releases import require_client
from .service import AuthError, request_application

router = APIRouter()


class BillableItem(Body):
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(max_length=200)
    kind: Literal['image','video']
    units: int = Field(ge=1, le=86400)


class Reservation(Body):
    device_id: str = Field(min_length=16, max_length=128)
    event_id: str = Field(pattern=r'^[a-f0-9-]{36}$')
    item: BillableItem | None = None


class Adjustment(Body):
    action: Literal['set', 'add']
    mode: Literal['manual', 'daily']
    amount: int | None = Field(ge=0, le=1000000000)
    version: str = Field(min_length=1, max_length=180)


@router.post('/api/v1/auth/quota/reserve')
def reserve(body: Reservation, request: Request, authorization: str = Header(default='', max_length=256)):
    require_client(request)
    auth = request.app.state.auth
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() != 'bearer' or not 40 <= len(token) <= 128:
        raise AuthError(401, 'invalid_session', '请先登录')
    app = request_application(request)
    user = auth.verify(token, body.device_id, app)['user']['id']
    with auth.store.connect(write=True) as db:
        quota.reserve(db, user, app, body.event_id, auth.now())
        from . import billing
        i = body.item
        billing.reserve(db, user, app, body.event_id, auth.now(), (i.provider,i.model,i.kind,i.units) if i else None)
    return {'reserved': True, 'event_id': body.event_id}


def access(request, db, name, write=False):
    role, actor, _ = browser_session(request, db, csrf=write)
    row = db.execute('SELECT id FROM users WHERE username=?', (target_name(name),)).fetchone()
    if row:
        uid = row[0]
        if role == 'admin':
            return uid, actor['username'], True
        if actor['id'] != uid and quota.owner_of(db, uid) == actor['id']:
            return uid, 'team:'+actor['username'], True
        if actor['id'] == uid and not write:
            return uid, actor['username'], False
    raise AuthError(404, 'quota_account_missing', '账号不存在或没有额度管理权限')


def display(info, editable):
    names = ('mode', 'base', 'extra', 'remaining', 'held', 'spent', 'child', 'version')
    out = {k: info[k] for k in names}
    if editable or not info['child']:
        out.update(group_capacity=info['capacity'], unallocated_remaining=info['free'],
                   allocatable=info['allocatable'], group_used=info['group_used'])
    return dict(out, editable=editable)


@router.get('/admin/api/quotas/{name}')
def get_quota(name: str, request: Request):
    auth = request.app.state.auth
    with auth.store.connect() as db:
        db.execute('BEGIN')
        uid, _, editable = access(request, db, name)
        return display(quota.balance(db, uid, auth.now()), editable)


@router.post('/admin/api/quotas/{name}')
def adjust(name: str, body: Adjustment, request: Request):
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        uid, actor, _ = access(request, db, name, write=True)
        info = quota.change(db, uid, auth.now(), body)
        db.execute('INSERT INTO admin_audit(at,administrator,action,target) VALUES(?,?,?,?)',
                   (auth.now(), actor, 'quota_'+body.action, f'{name} {info["mode"]} {body.amount}'))
        return display(info, True)


@router.get('/admin/quota.js')
def javascript():
    return FileResponse(WEB/'quota.js', media_type='text/javascript')
