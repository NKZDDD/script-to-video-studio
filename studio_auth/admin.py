"""Browser administration, with separate principals and HTTPS-only cookie sessions."""
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
import secrets
import sqlite3

from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .service import APPLICATIONS, AuthError, PASSWORDS, PASSWORD_SLOTS, applications_for, digest, username, validate_password

COOKIE = '__Host-studio_admin'
WEB = Path(__file__).parent / 'web'
router = APIRouter()


@contextmanager
def password_slot():
    if not PASSWORD_SLOTS.acquire(blocking=False):
        raise AuthError(503, 'auth_busy', '服务繁忙，请稍后重试')
    try:
        yield
    finally:
        PASSWORD_SLOTS.release()


def set_admin(auth, name, password, *, create=False):
    name = username(name)
    validate_password(password)
    with password_slot():
        encoded = PASSWORDS.hash(password)
    with auth.store.connect(write=True) as db:
        if create:
            db.execute('INSERT INTO administrators VALUES(?,?)', (name, encoded))
        else:
            if not db.execute('SELECT 1 FROM administrators WHERE username=?', (name,)).fetchone():
                raise ValueError('管理员不存在')
            db.execute('UPDATE administrators SET password_hash=? WHERE username=?', (encoded, name))
        db.execute('DELETE FROM admin_sessions WHERE username=?', (name,))


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Credentials(Body):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=128)

    @field_validator('username')
    @classmethod
    def normalize(cls, value):
        return username(value)


class NewUser(Credentials):
    applications: list[Literal['studio','batch']] = Field(default_factory=lambda:list(APPLICATIONS), min_length=1, max_length=2)
    password: str = Field(min_length=12, max_length=128)
    expires_at: int | None = Field(default=None, ge=0, le=253402300799)
    max_devices: int = Field(default=0, ge=0, le=100000)


class UpdateUser(Body):
    applications: list[Literal['studio','batch']] | None = Field(default=None, min_length=1, max_length=2)
    enabled: bool | None = None
    expires_at: int | None = Field(default=None, ge=0, le=253402300799)
    max_devices: int | None = Field(default=None, ge=0, le=100000)


class Password(Body):
    password: str = Field(min_length=12, max_length=128)


def browser_session(request, db, *, csrf=False):
    auth = request.app.state.auth
    token = request.cookies.get(COOKIE, '')
    if not 40 <= len(token) <= 128:
        raise AuthError(401, 'admin_login_required', '请先登录管理后台')
    args = (digest(token), auth.now())
    row = db.execute('SELECT username FROM admin_sessions WHERE token_hash=? AND expires_at>?', args).fetchone()
    role = 'admin'
    if not row:
        role = 'user'
        row = db.execute('SELECT u.id,u.username,u.enabled,u.expires_at FROM team_sessions s '
                         'JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?', args).fetchone()
        if not row:
            raise AuthError(401, 'login_required', '请重新登录')
        auth._account(row)
    expected = digest('csrf:' + token)
    if csrf and not secrets.compare_digest(request.headers.get('x-csrf-token', '').encode(), expected.encode()):
        raise AuthError(403, 'csrf_failed', '页面校验已失效，请刷新后重试')
    return role, row, expected


def current(request, *, csrf=False):
    with request.app.state.auth.store.connect() as db:
        role, row, expected = browser_session(request, db, csrf=csrf)
    if role != 'admin':
        raise AuthError(403, 'admin_required', '此操作仅限平台管理员')
    return row['username'], expected


def record(request, actor, action, target):
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        db.execute('INSERT INTO admin_audit(at,administrator,action,target) VALUES(?,?,?,?)',
                   (auth.now(), actor, action, target))


@router.get('/admin/')
@router.get('/admin')
def index():
    return FileResponse(WEB/'index.html', media_type='text/html')


@router.get('/admin/app.js')
def javascript():
    return FileResponse(WEB/'app.js', media_type='text/javascript')


@router.get('/admin/style.css')
def stylesheet():
    return FileResponse(WEB/'style.css', media_type='text/css')


@router.post('/admin/api/login')
def login(body: Credentials, request: Request, response: Response):
    auth = request.app.state.auth
    ip = request.client.host if request.client else 'unknown'
    with auth.store.connect() as db:
        row = db.execute('SELECT * FROM administrators WHERE username=?', (body.username,)).fetchone()
        same_name_user = row and db.execute('SELECT 1 FROM users WHERE username=?', (body.username,)).fetchone()
    is_admin = False
    if row:
        auth.rate([('admin:ip:'+digest(ip), 20), ('admin:user:'+digest(body.username), 10)])
        with password_slot():
            try:
                is_admin = PASSWORDS.verify(row['password_hash'], body.password)
            except (VerificationError, InvalidHashError):
                pass
        if not is_admin and not same_name_user:
            raise AuthError(401, 'invalid_credentials', '账号或密码不正确')
    if not is_admin:
        user, rehash = auth.authenticate_password(body.username, body.password, ip)
    token = secrets.token_urlsafe(32)
    with auth.store.connect(write=True) as db:
        old = (auth.now(), digest(request.cookies.get(COOKIE, '')))
        db.execute('DELETE FROM admin_sessions WHERE expires_at<=? OR token_hash=?', old)
        db.execute('DELETE FROM team_sessions WHERE expires_at<=? OR token_hash=?', old)
        if is_admin:
            latest = db.execute('SELECT password_hash FROM administrators WHERE username=?', (body.username,)).fetchone()
            if not latest or latest['password_hash'] != row['password_hash']:
                raise AuthError(401, 'invalid_credentials', '管理员信息已更新，请重新登录')
            db.execute('INSERT INTO admin_sessions VALUES(?,?,?)', (digest(token), body.username, auth.now()+8*3600))
        else:
            auth.checked_login_account(db, user, rehash)
            db.execute('INSERT INTO team_sessions VALUES(?,?,?)', (digest(token), user['id'], auth.now()+8*3600))
        apps = list(APPLICATIONS) if is_admin else applications_for(db, user['id'])
    response.set_cookie(COOKIE, token, max_age=8*3600, secure=True, httponly=True, samesite='strict', path='/')
    if is_admin:
        record(request, body.username, 'login', body.username)
    return {'username': body.username, 'role': 'admin' if is_admin else 'user', 'csrf_token': digest('csrf:'+token), 'applications': apps}


@router.get('/admin/api/me')
def me(request: Request):
    with request.app.state.auth.store.connect() as db:
        role, user, csrf = browser_session(request, db)
        apps = list(APPLICATIONS) if role=='admin' else applications_for(db,user['id'])
    return {'username': user['username'], 'role': role, 'csrf_token': csrf, 'applications': apps}


@router.post('/admin/api/logout')
def logout(request: Request, response: Response):
    with request.app.state.auth.store.connect(write=True) as db:
        role, user, _ = browser_session(request, db, csrf=True)
        token = (digest(request.cookies[COOKIE]),)
        db.execute('DELETE FROM admin_sessions WHERE token_hash=?', token)
        db.execute('DELETE FROM team_sessions WHERE token_hash=?', token)
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='strict', path='/')
    if role == 'admin':
        record(request, user['username'], 'logout', user['username'])
    return {'ok': True}


@router.get('/admin/api/users')
def users(request: Request, q: str = '', page: int = 1, application: Literal['studio','batch'] | None = None):
    current(request)
    q = q.strip()[:64]
    page = max(1, min(page, 1000000))
    auth = request.app.state.auth
    with auth.store.connect() as db:
        source = ' FROM users u LEFT JOIN user_application_access a ON a.user_id=u.id '
        where = ' WHERE instr(u.username,?)>0'
        args = [q]
        if application:
            where += " AND COALESCE(a.scope,'both') IN ('both',?)"
            args.append(application)
        total = db.execute('SELECT COUNT(*)'+source+where, args).fetchone()[0]
        rows = db.execute('SELECT u.id,u.username,u.enabled,u.expires_at,u.max_devices,u.created_at,p.username AS owner,a.scope'+source+
                          ' LEFT JOIN team_members t ON t.child_id=u.id LEFT JOIN users p ON p.id=t.owner_id '+
                          where+' ORDER BY u.created_at DESC,u.username LIMIT 50 OFFSET ?', (*args,(page-1)*50)).fetchall()
    accounts = [dict(r) for r in rows]
    for row in accounts:
        scope = row.pop('scope')
        row['applications'] = list(APPLICATIONS) if scope in (None,'both') else [scope]
    return {'users': accounts, 'total': total, 'page': page, 'server_time': auth.now()}


@router.post('/admin/api/users')
def create_user(body: NewUser, request: Request):
    actor, _ = current(request, csrf=True)
    try:
        with password_slot():
            request.app.state.auth.create_user(body.username, body.password, body.expires_at, body.max_devices, body.applications)
    except ValueError as exc:
        raise AuthError(422, 'invalid_account', str(exc)) from None
    except sqlite3.IntegrityError:
        raise AuthError(409, 'user_exists', '该账号已存在') from None
    record(request, actor, 'create_user', body.username)
    return {'ok': True}


def target_name(value):
    try:
        return username(value)
    except ValueError:
        raise AuthError(422, 'invalid_username', '账号格式不正确') from None


def change(request, name, **values):
    try:
        request.app.state.auth.manage_user(name, **values)
    except ValueError as exc:
        raise AuthError(400, 'invalid_update', str(exc)) from None


@router.post('/admin/api/users/{name}/settings')
def update_user(name: str, body: UpdateUser, request: Request):
    actor, _ = current(request, csrf=True)
    name = target_name(name)
    values = body.model_dump(exclude_unset=True)
    if not values or any(values[k] is None for k in ('enabled', 'max_devices', 'applications') if k in values):
        raise AuthError(422, 'invalid_update', '请选择要修改的设置')
    change(request, name, **values)
    record(request, actor, 'update_settings', name)
    return {'ok': True}


@router.post('/admin/api/users/{name}/password')
def password(name: str, body: Password, request: Request):
    actor, _ = current(request, csrf=True)
    name = target_name(name)
    with password_slot():
        change(request, name, password=body.password)
    record(request, actor, 'reset_password', name)
    return {'ok': True}


@router.post('/admin/api/users/{name}/revoke')
def revoke(name: str, request: Request):
    actor, _ = current(request, csrf=True)
    name = target_name(name)
    change(request, name, revoke=True)
    record(request, actor, 'revoke_sessions', name)
    return {'ok': True}


@router.get('/admin/api/users/{name}/sessions')
def sessions(name: str, request: Request, application: Literal['studio','batch'] | None = None):
    current(request)
    name = target_name(name)
    auth = request.app.state.auth
    with auth.store.connect() as db:
        rows = db.execute('SELECT s.id,s.device_name,s.created_at,s.last_seen_at,s.expires_at,s.revoked_at,r.reason,a.application '
                          'FROM sessions s JOIN users u ON u.id=s.user_id '
                          'LEFT JOIN session_applications a ON a.session_id=s.id '
                          'LEFT JOIN session_revocations r ON r.session_id=s.id WHERE u.username=? AND (? IS NULL OR a.application=?) '
                          'ORDER BY s.created_at DESC LIMIT 100', (name,application,application)).fetchall()
    return {'sessions': [dict(r) for r in rows], 'server_time': auth.now()}
