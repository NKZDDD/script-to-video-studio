"""Wallet management, model prices and a scoped per-task statement."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field

from . import billing
from .admin import WEB, Body, browser_session, current
from .quota_api import access
from .service import AuthError, applications_for
from .team import usage_dates

router = APIRouter()


class WalletEdit(Body):
    # Integer 0.0001 CNY in both directions, including optimistic comparison.
    amount: int | None = Field(ge=0, le=10**13)
    expected: int | None = Field(ge=0, le=10**13)
    owner: str = Field(min_length=1, max_length=128)


class PriceEdit(Body):
    customer: str = Field(default='', max_length=64)
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    kind: Literal['image', 'video']
    rate: int | None = Field(ge=0, le=10**8)
    expected: int | None = Field(ge=0, le=10**8)


class VerifiedDuration(Body):
    output_ms: int = Field(ge=1, le=86400000)


@router.get('/admin/billing.js')
def javascript():
    return FileResponse(WEB / 'billing.js', media_type='text/javascript')


@router.get('/admin/api/billing/prices')
def prices(request: Request, customer: str = ''):
    current(request)
    with request.app.state.auth.store.connect() as db:
        uid = access(request, db, customer)[0] if customer else ''
        rows = db.execute(
            """SELECT provider,model,kind,rate,customer<>'' AS special
                             FROM money_prices WHERE customer IN ('',?) ORDER BY provider,model,kind,special""",
            (uid,),
        )
        models = db.execute("""SELECT DISTINCT json_extract(payload,'$.provider') provider,
            json_extract(payload,'$.model') model,json_extract(payload,'$.kind') kind FROM usage_reports
            WHERE json_extract(payload,'$.model')<>''
            UNION SELECT k.provider,m.value,'' FROM key_library k JOIN json_each(k.config,'$.models') m
            WHERE k.enabled=1 AND m.type='text' AND m.value<>'' ORDER BY 1,2""")
        return {'prices': [dict(r) for r in rows], 'models': [dict(r) for r in models]}


@router.post('/admin/api/billing/prices')
def edit_price(body: PriceEdit, request: Request):
    actor, _ = current(request, csrf=True)
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        uid = access(request, db, body.customer)[0] if body.customer else ''
        key = (uid, body.provider.strip(), body.model.strip(), body.kind)
        if not key[1] or not key[2]:
            raise AuthError(422, 'missing_price_key', '请填写服务商和模型 ID')
        old = db.execute(
            'SELECT rate FROM money_prices WHERE (customer,provider,model,kind)=(?,?,?,?)', key
        ).fetchone()
        if (old[0] if old else None) != body.expected:
            raise AuthError(409, 'price_changed', '价格已更新，请刷新后核对')
        if body.rate is None:
            db.execute('DELETE FROM money_prices WHERE (customer,provider,model,kind)=(?,?,?,?)', key)
        else:
            db.execute('INSERT OR REPLACE INTO money_prices VALUES(?,?,?,?,?)', (*key, body.rate))
        db.execute(
            'INSERT INTO admin_audit VALUES(NULL,?,?,?,?)',
            (auth.now(), actor, 'model_price', f'{key} {body.expected} -> {body.rate}'),
        )
    return {'ok': True}


@router.post('/admin/api/billing/accounts/{name}/balance')
def balance_edit(name: str, body: WalletEdit, request: Request):
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        uid, actor, _ = access(request, db, name, write=True)
        billing.set_balance(db, uid, body.amount, body.expected, body.owner)
        db.execute(
            'INSERT INTO admin_audit VALUES(NULL,?,?,?,?)',
            (auth.now(), actor, 'wallet_balance', f'{name} {body.expected} -> {body.amount}'),
        )
    return {'ok': True}


@router.get('/admin/api/billing/accounts/{name}')
def statement(
    name: str,
    request: Request,
    page: int = Query(1, ge=1, le=1000000),
    team: bool = True,
    application: Literal['studio', 'batch'] | None = None,
    period: Literal['today', 'last7', 'last30', 'all', 'custom'] = 'today',
    start_date: date | None = None,
    end_date: date | None = None,
):
    auth = request.app.state.auth
    lower, upper, _ = usage_dates(period, start_date, end_date, 0, auth.now())
    with auth.store.connect() as db:
        db.execute('BEGIN')
        uid, _, editable = access(request, db, name)
        role, viewer, _ = browser_session(request, db)
        info = billing.wallet(db, uid)
        # Both the administrative role and the current parent can adjust a child's share.
        where = ['a.created>=?']
        args = [lower]
        if upper is not None:
            where.append('a.created<?')
            args.append(upper)
        if role == 'user':
            apps = applications_for(db, viewer['id'])
            if application and application not in apps:
                raise AuthError(403, 'application_not_granted', '账号未开通此应用')
            where.append('a.application IN (' + ','.join('?' for _ in apps) + ')')
            args.extend(apps)
        if application:
            where.append('a.application=?')
            args.append(application)
        if role == 'user' and uid != viewer['id']:
            where.append('a.owner=? AND a.user_id=? AND a.created>=m.usage_from AND m.owner_id=?')
            args.extend((viewer['id'], uid, viewer['id']))
        elif team:
            # The wallet owner keeps their own financial receipts when an employee moves.
            where.append(
                '(a.user_id=? OR (a.owner=? AND (a.funded=1 OR (m.owner_id=? AND a.created>=m.usage_from))))'
            )
            args.extend((uid, uid, uid))
        else:
            where.append('a.user_id=?')
            args.append(uid)
        source = (
            ' FROM money_attempts a JOIN users u ON u.id=a.user_id LEFT JOIN team_members m '
            'ON m.child_id=a.user_id WHERE ' + ' AND '.join(where)
        )
        totals = """COUNT(*) attempts, SUM(a.state='held') pending,
              SUM(CASE WHEN a.state='completed' AND a.kind='image' THEN a.units ELSE 0 END) images,
              SUM(CASE WHEN a.state='completed' THEN COALESCE(a.actual_ms,0) ELSE 0 END) video_ms,
              SUM(CASE WHEN a.state='held' AND a.funded THEN a.units*a.rate ELSE 0 END) held,
              SUM(COALESCE(a.charged,0)) cost,
              SUM(CASE WHEN a.funded THEN COALESCE(a.charged,0) ELSE 0 END) debited,
              SUM(CASE WHEN a.state='completed' AND a.rate IS NULL THEN 1 ELSE 0 END) unpriced"""
        models = db.execute(
            'SELECT a.provider,a.model,a.kind,'
            + totals
            + source
            + ' GROUP BY a.provider,a.model,a.kind ORDER BY a.provider,a.model,a.kind',
            args,
        ).fetchall()
        employees = db.execute(
            'SELECT u.username,' + totals + source + ' GROUP BY u.username ORDER BY u.username', args
        ).fetchall()
        needs_duration = "a.state='held' AND a.kind='video' AND a.actual_ms IS 0"
        rows = db.execute(
            'SELECT u.username,a.event_id,a.application,a.provider,a.model,a.kind,a.units,a.rate,'
            'a.state,a.actual_ms,a.charged,a.created,a.funded,'
            + needs_duration
            + ' AS needs_duration'
            + source
            + ' ORDER BY a.created DESC,a.event_id DESC LIMIT 51 OFFSET ?',
            (*args, (page - 1) * 50),
        ).fetchall()
        return {
            'wallet': info,
            'editable': editable,
            'admin': role == 'admin',
            'models': [dict(r) for r in models],
            'employees': [dict(r) for r in employees],
            'items': [dict(r) for r in rows[:50]],
            'more': len(rows) > 50,
        }


@router.post('/admin/api/billing/accounts/{name}/duration/{event_id}')
def verified_duration(name: str, event_id: str, body: VerifiedDuration, request: Request):
    actor, _ = current(request, csrf=True)
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        uid = access(request, db, name)[0]
        row = db.execute(
            'SELECT * FROM money_attempts WHERE user_id=? AND event_id=?', (uid, event_id)
        ).fetchone()
        if not row or row['kind'] != 'video' or row['state'] != 'held':
            raise AuthError(409, 'bill_closed', '任务尚未预留或已经结算')
        if row['actual_ms'] != 0:
            raise AuthError(409, 'not_completed', '请先确认原任务已完成并上报')
        billing.settle(db, row, 'completed', body.output_ms)
        db.execute(
            'INSERT INTO admin_audit VALUES(NULL,?,?,?,?)',
            (auth.now(), actor, 'billing_duration', f'{name} {event_id} {body.output_ms}ms'),
        )
    return {'ok': True}
