"""Account-scoped dashboard and administrator-managed parent/child assignments."""
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field

from . import quota

from .admin import Body, WEB, browser_session, current, target_name
from .service import AuthError, applications_for
from .store import audit

router = APIRouter()


@router.get('/admin/team.js')
def javascript():
    return FileResponse(WEB/'team.js', media_type='text/javascript')


@router.get('/admin/team.css')
def stylesheet():
    return FileResponse(WEB/'team.css', media_type='text/css')


class Ownership(Body):
    owner: str = Field(max_length=64)
    previous_owner: str = Field(max_length=64)
    include_history: bool = False


def ownership(db, name):
    row = db.execute('SELECT u.id, p.username AS owner FROM users u '
                     'LEFT JOIN team_members t ON t.child_id=u.id LEFT JOIN users p ON p.id=t.owner_id '
                     'WHERE u.username=?', (target_name(name),)).fetchone()
    if not row:
        raise AuthError(404, 'user_missing', '账号不存在')
    return row


@router.get('/admin/api/users/{name}/owner')
def get_owner(name: str, request: Request):
    current(request)
    with request.app.state.auth.store.connect() as db:
        return {'owner': ownership(db, name)['owner'] or ''}


@router.post('/admin/api/users/{name}/owner')
def set_owner(name: str, body: Ownership, request: Request):
    actor, _ = current(request, csrf=True)
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        name = target_name(name)
        child = ownership(db, name)
        old = child['owner'] or ''
        if old != body.previous_owner:
            raise AuthError(409, 'owner_changed', '归属已变更，请重新打开后核对')
        new = target_name(body.owner) if body.owner else ''
        if new == old:
            return {'owner': new}
        from .quota import owner_of, policy, write_policy
        old_root = owner_of(db, child['id'])
        from . import billing
        billing.change_owner(db, child['id'], old_root, new)
        db.execute('DELETE FROM quota_shares WHERE child=?', (child['id'],))
        if new:
            owner = ownership(db, new)
            if (owner['id'] == child['id'] or owner['owner'] or
                    db.execute('SELECT 1 FROM team_members WHERE owner_id=?', (child['id'],)).fetchone()):
                raise AuthError(409, 'invalid_hierarchy', '主账号与子账号须为不同账号，每个账号只能处于一层')
            db.execute('INSERT INTO team_members(child_id,owner_id,usage_from) VALUES(?,?,?) '
                       'ON CONFLICT(child_id) DO UPDATE SET owner_id=excluded.owner_id,usage_from=excluded.usage_from',
                       (child['id'], owner['id'], 0 if body.include_history else auth.now()))
            db.execute('INSERT OR REPLACE INTO task_bindings VALUES(?,lower(hex(randomblob(16))),?)',
                       (child['id'], auth.now()))
        else:
            db.execute('DELETE FROM team_members WHERE child_id=?', (child['id'],))
        for root in {old_root, owner_of(db, child['id']), child['id']}:
            write_policy(db, policy(db, root))
        db.execute('INSERT INTO admin_audit(at,administrator,action,target) VALUES(?,?,?,?)',
                   (auth.now(), actor, 'set_team_owner', f'{name} {old} -> {new} history={bool(new and body.include_history)}'))
    return {'owner': new}


def principal(request, db, *, csrf=False):
    role, user, _ = browser_session(request, db, csrf=csrf)
    if role != 'user':
        raise AuthError(403, 'customer_required', '请在管理员账号列表查看用量')
    return user


def usage_dates(period, start, end, days, now):
    """Convert inclusive Beijing calendar dates to a half-open timestamp range."""
    if period == 'custom':
        if start is None or end is None or start > end:
            raise AuthError(422, 'invalid_date_range', '请填写开始和结束日期，结束日期须在开始日期当天或之后')
    elif start is not None or end is not None:
        raise AuthError(422, 'invalid_date_range', '请使用自定义日期范围')
    elif period in ('today', 'last7', 'last30'):
        count = {'today':1, 'last7':7, 'last30':30}[period]
        end = date(1970, 1, 1) + timedelta(days=quota.day_number(now))
        start = end - timedelta(days=count-1)
    else:
        # Earlier clients use days for a rolling window and zero for all time.
        return (now-days*86400 if period is None and days else 0), None, None
    epoch = date(1970, 1, 1)
    lower = (start-epoch).days * 86400 - 8*3600
    upper = ((end-epoch).days+1) * 86400 - 8*3600
    return lower, upper, {'start':start.isoformat(), 'end':end.isoformat()}


@router.get('/admin/api/team/members')
def members(request: Request, page: int = Query(1, ge=1, le=1000000), days: int = Query(0, ge=0, le=366),
            application: Literal['studio','batch'] | None = None,
            period: Literal['today','last7','last30','all','custom'] | None = None,
            start_date: date | None = None, end_date: date | None = None):
    auth = request.app.state.auth
    with auth.store.connect() as db:
        db.execute('BEGIN')
        user = principal(request, db)
        now = auth.now()
        lower, upper, date_range = usage_dates(period, start_date, end_date, days, now)
        uid = user['id']
        apps = applications_for(db, uid)
        if application is not None and application not in apps:
            raise AuthError(403,'application_not_granted','此账号未开通当前应用')
        selected = application or (apps[0] if len(apps)==1 else None)
        total = db.execute('SELECT COUNT(*) FROM team_members WHERE owner_id=?', (uid,)).fetchone()[0]
        rows = db.execute('SELECT u.id,u.username,u.enabled,u.expires_at,t.usage_from FROM team_members t '
                          'JOIN users u ON u.id=t.child_id WHERE t.owner_id=? ORDER BY u.username LIMIT 50 OFFSET ?',
                          (uid, (page-1)*50)).fetchall()
        accounts = {r['id']: dict(username=r['username'], enabled=bool(r['enabled']), expires_at=r['expires_at'],
                                  usage_from=r['usage_from'], models=[]) for r in rows}
        accounts[uid] = dict(username=user['username'], enabled=True, expires_at=user['expires_at'], usage_from=0, models=[])
        balances = quota.group_balances(db, quota.owner_of(db, uid), accounts, now)
        for member_id, account in accounts.items():
            b = balances[member_id]
            account['quota'] = {key: b[key] for key in ('base', 'extra', 'remaining')}
        own_balance = balances[uid]
        quota_view = dict(mode=own_balance['mode'], next_reset_at=(
            (quota.day_number(now)+1)*86400-8*3600 if own_balance['mode']=='daily' else None))
        if total:
            quota_view.update(group_capacity=own_balance['capacity'], free=own_balance['free'], allocatable=own_balance['allocatable'],
                              version=own_balance['version'])
        slots = ','.join('?' for _ in accounts)
        results = db.execute(f"""
            SELECT r.user_id, json_extract(r.payload,'$.model') model,
                   json_extract(r.payload,'$.kind') kind, r.status, COUNT(*) n, SUM(r.execution_failed) execution_failed
            FROM reconciled_usage r LEFT JOIN team_members t ON t.child_id=r.user_id AND t.owner_id=?
            WHERE (r.user_id=? OR t.owner_id IS NOT NULL) AND r.user_id IN ({slots}) AND COALESCE(json_extract(r.payload,'$.resumed'),0)=0
              AND json_extract(r.payload,'$.started_at')>=MAX(COALESCE(t.usage_from,0),?)
              AND (? IS NULL OR json_extract(r.payload,'$.started_at')<?)
              AND (? IS NULL OR json_extract(r.payload,'$.application')=?)
            GROUP BY r.user_id,model,kind,status ORDER BY model,kind,status
        """, (uid, uid, *accounts, lower, upper, upper, selected, selected))
        grouped = {}
        for r in results:
            key = (r['user_id'], r['model'], r['kind'])
            if key not in grouped:
                grouped[key] = dict(model=r['model'], kind=r['kind'], completed=0, failed=0, pending=0, unknown=0,
                                    execution_failed=0)
                accounts[r['user_id']]['models'].append(grouped[key])
            status = r['status'] if r['status'] in ('completed', 'failed', 'unknown') else 'pending'
            grouped[key][status] += r['n']
            grouped[key]['execution_failed'] += r['execution_failed']
    own = accounts.pop(uid)
    return {'self': own, 'members': list(accounts.values()), 'total': total, 'page': page, 'server_time': now, 'quota': quota_view,
            'applications': apps, 'application': selected, 'date_range': date_range}


@router.post('/admin/api/team/members/{name}/disable')
def disable(name: str, request: Request):
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        actor = principal(request, db, csrf=True)
        child = db.execute('SELECT u.id,u.enabled FROM team_members t JOIN users u ON u.id=t.child_id '
                           'WHERE t.owner_id=? AND u.username=?', (actor['id'], target_name(name))).fetchone()
        if not child:
            raise AuthError(404, 'member_missing', '子账号不存在或归属已变更')
        if child['enabled']:
            db.execute('UPDATE users SET enabled=0 WHERE id=?', (child['id'],))
            auth.revoke_account_sessions(db, child['id'], 'team_disabled')
            audit(db, auth.now(), 'team_disable', child['id'])
            db.execute('INSERT INTO admin_audit(at,administrator,action,target) VALUES(?,?,?,?)',
                       (auth.now(), 'team:'+actor['username'], 'disable_child', target_name(name)))
    return {'enabled': False}
