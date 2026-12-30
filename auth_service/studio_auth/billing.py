"""Prepaid CNY. All monetary values are integer ten-thousandths of a yuan."""

import json

from .quota import owner_of
from .service import AuthError

SCHEMA = """
CREATE TABLE IF NOT EXISTS money_wallets(
    owner TEXT PRIMARY KEY REFERENCES users(id), free INTEGER NOT NULL CHECK(free>=0));
CREATE TABLE IF NOT EXISTS money_shares(
    owner TEXT NOT NULL REFERENCES money_wallets(owner), child TEXT NOT NULL REFERENCES users(id),
    free INTEGER NOT NULL CHECK(free>=0), PRIMARY KEY(owner,child));
CREATE TABLE IF NOT EXISTS money_prices(
    customer TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL,
    rate INTEGER NOT NULL CHECK(rate>=0), PRIMARY KEY(customer,provider,model,kind));
CREATE TABLE IF NOT EXISTS money_attempts(
    user_id TEXT NOT NULL, event_id TEXT NOT NULL, owner TEXT NOT NULL, application TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL, units INTEGER NOT NULL,
    rate INTEGER, funded INTEGER NOT NULL, refund_to TEXT NOT NULL, state TEXT NOT NULL,
    actual_ms INTEGER, charged INTEGER, created INTEGER NOT NULL, PRIMARY KEY(user_id,event_id));
CREATE INDEX IF NOT EXISTS money_team_period ON money_attempts(owner,created);
CREATE INDEX IF NOT EXISTS money_recent ON money_attempts(created);
CREATE INDEX IF NOT EXISTS money_pending ON money_attempts(owner,refund_to) WHERE state='held' AND funded=1;
"""


def wallet(db, uid):
    owner = owner_of(db, uid)
    root = db.execute('SELECT free FROM money_wallets WHERE owner=?', (owner,)).fetchone()
    shares = db.execute(
        'SELECT COALESCE(SUM(free),0),COALESCE(SUM(CASE WHEN child=? THEN free END),0) '
        'FROM money_shares WHERE owner=?',
        (uid, owner),
    ).fetchone()
    held = db.execute(
        """SELECT COALESCE(SUM(units*rate),0),
                         COALESCE(SUM(CASE WHEN refund_to=? THEN units*rate END),0) FROM money_attempts
                         WHERE owner=? AND funded=1 AND state='held'""",
        (uid, owner),
    ).fetchone()
    free = (root[0] if root else 0) if owner == uid else shares[1]
    total = ((root[0] if root else 0) + shares[0] + held[0]) if owner == uid else free + held[1]
    return {
        'enabled': root is not None,
        'child': uid != owner,
        'free': free,
        'held': held[0] if uid == owner else held[1],
        'balance': total,
        'owner': owner,
    }


def move_free(db, owner, uid, delta):
    if uid == owner:
        db.execute('UPDATE money_wallets SET free=free+? WHERE owner=?', (delta, owner))
    else:
        db.execute('INSERT OR IGNORE INTO money_shares VALUES(?,?,0)', (owner, uid))
        db.execute('UPDATE money_shares SET free=free+? WHERE owner=? AND child=?', (delta, owner, uid))


def set_balance(db, uid, amount, expected, expected_owner):
    info = wallet(db, uid)
    if expected_owner != info['owner'] or expected != (info['balance'] if info['enabled'] else None):
        raise AuthError(409, 'wallet_changed', '余额或账号归属已变化，请刷新后再保存')
    if not info['enabled']:
        if info['child']:
            raise AuthError(409, 'wallet_disabled', '请先由管理员为主账号设置团队余额')
        db.execute('INSERT INTO money_wallets VALUES(?,0)', (uid,))
    if amount is None:
        if (
            info['child']
            or info['balance']
            or db.execute(
                "SELECT 1 FROM money_attempts WHERE owner=? AND funded=1 AND state='held' LIMIT 1", (uid,)
            ).fetchone()
        ):
            raise AuthError(409, 'wallet_not_empty', '请先结清余额和预留，再停用金额管控')
        db.execute('DELETE FROM money_shares WHERE owner=?', (uid,))
        db.execute('DELETE FROM money_wallets WHERE owner=?', (uid,))
        return
    delta = amount - info['balance']
    if info['free'] + delta < 0:
        raise AuthError(409, 'money_reserved', '新余额不足以覆盖已预留或已分配金额')
    if info['child']:
        if delta > wallet(db, info['owner'])['free']:
            raise AuthError(409, 'money_exhausted', '主账号可分配余额不足')
        move_free(db, info['owner'], info['owner'], -delta)
    move_free(db, info['owner'], uid, delta)


def change_owner(db, uid, old_owner, new_owner):
    if old_owner == uid and new_owner:
        info = wallet(db, uid)
        if info['balance'] or info['held']:
            raise AuthError(409, 'wallet_not_empty', '请先结清该主账号的余额和预留，再调整归属')
        return
    row = db.execute('SELECT free FROM money_shares WHERE owner=? AND child=?', (old_owner, uid)).fetchone()
    if row:
        move_free(db, old_owner, old_owner, row[0])
        db.execute('DELETE FROM money_shares WHERE owner=? AND child=?', (old_owner, uid))
    db.execute(
        "UPDATE money_attempts SET refund_to=? WHERE owner=? AND refund_to=? AND state='held'",
        (old_owner, old_owner, uid),
    )


def reserve(db, uid, app, event_id, now, item):
    info = wallet(db, uid)
    if item is None:
        if info['enabled']:
            raise AuthError(426, 'billing_client_required', '此账号已开启余额计费，请升级客户端后提交')
        return
    provider, model, kind, units = item
    if not info['enabled'] and not model:
        # Legacy personal configurations may delegate model choice to the adapter.
        return
    if (
        not provider
        or not model
        or kind not in ('image', 'video')
        or type(units) is not int
        or not (1 <= units <= (1 if kind == 'image' else 86400))
    ):
        raise AuthError(422, 'billing_item_invalid', '请核对任务的服务商、模型、张数或视频秒数')
    old = db.execute(
        'SELECT * FROM money_attempts WHERE user_id=? AND event_id=?', (uid, event_id)
    ).fetchone()
    if old:
        if (old['application'], old['provider'], old['model'], old['kind'], old['units']) != (
            app,
            *item,
        ) or old['state'] != 'held':
            raise AuthError(409, 'billing_conflict', '任务编号已使用或计价参数已变化，请核对原任务')
        return
    if db.execute('SELECT 1 FROM usage_reports WHERE user_id=? AND event_id=?', (uid, event_id)).fetchone():
        raise AuthError(409, 'billing_conflict', '任务已经上报，请核对原任务')
    owner = info['owner']
    price = db.execute(
        """SELECT rate FROM money_prices WHERE provider=? AND model=? AND kind=?
                           AND customer IN (?,?,'') ORDER BY CASE customer WHEN ? THEN 0 WHEN ? THEN 1 ELSE 2 END
                           LIMIT 1""",
        (provider, model, kind, uid, owner, uid, owner),
    ).fetchone()
    rate = price[0] if price else None
    if info['enabled']:
        if rate is None:
            raise AuthError(409, 'price_missing', '此模型尚未定价，请联系管理员后再提交')
        if rate * units > info['free']:
            raise AuthError(409, 'money_exhausted', '可用余额不足，任务尚未提交')
        move_free(db, owner, uid, -rate * units)
    db.execute(
        """INSERT INTO money_attempts(user_id,event_id,owner,application,provider,model,kind,units,
               rate,funded,refund_to,state,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,'held',?)""",
        (uid, event_id, owner, app, provider, model, kind, units, rate, info['enabled'], uid, now),
    )


def settle(db, row, status, actual_ms=None):
    if row['state'] != 'held' or status not in ('failed', 'completed'):
        return
    # Zero records confirmed delivery with no measurable duration. Keep this evidence
    # in the financial record even after short-lived diagnostics or relay files expire.
    if status == 'completed' and row['kind'] == 'video' and not actual_ms:
        db.execute(
            """UPDATE money_attempts SET actual_ms=0
                      WHERE user_id=? AND event_id=? AND state='held' AND actual_ms IS NULL""",
            (row['user_id'], row['event_id']),
        )
        return
    if status == 'failed' and row['actual_ms'] == 0:
        return
    rate = row['rate']
    charged = None
    if rate is not None:
        charged = 0 if status == 'failed' else rate * row['units']
        if status == 'completed' and row['kind'] == 'video':
            # Settle the delivered duration, capped at the price authorized on submission.
            charged = min(charged, (actual_ms * rate + 500) // 1000)
    closed = db.execute(
        """UPDATE money_attempts SET state=?,actual_ms=?,charged=?
                           WHERE user_id=? AND event_id=? AND state='held'""",
        (status, actual_ms if status == 'completed' else None, charged, row['user_id'], row['event_id']),
    )
    if closed.rowcount and row['funded']:
        move_free(db, row['owner'], row['refund_to'], rate * row['units'] - charged)


def reconcile(db, uid, event_id):
    row = db.execute(
        """SELECT a.*,r.status,r.payload FROM money_attempts a JOIN reconciled_usage r
        USING(user_id,event_id) WHERE a.user_id=? AND a.event_id=? AND a.state='held'
        AND a.application=json_extract(r.payload,'$.application') AND a.provider=json_extract(r.payload,'$.provider')
        AND a.model=json_extract(r.payload,'$.model') AND a.kind=json_extract(r.payload,'$.kind')
        AND NOT json_extract(r.payload,'$.resumed')""",
        (uid, event_id),
    ).fetchone()
    if row:
        status = confirmed_status(db, uid, event_id, row['status'])
        settle(db, row, status, json.loads(row['payload']).get('output_ms'))


def confirmed_status(db, uid, event_id, reported):
    relay = db.execute('SELECT state FROM relay_jobs WHERE id=? AND owner=?', (event_id, uid)).fetchone()
    if not relay or (relay[0] == 'upload' and reported == 'failed'):
        return reported
    return {'ready': 'completed', 'failed': 'failed'}.get(relay[0])


def relay_result(db, job, state, actual_ms):
    if state in ('ready', 'failed'):
        from . import quota
        relay = db.execute('SELECT owner,application FROM relay_jobs WHERE id=? AND state=?', (job, state)).fetchone()
        if not relay:
            return
        status = 'completed' if state == 'ready' else 'failed'
        quota.settle(db, relay['owner'], relay['application'], job, status)
        row = db.execute(
            'SELECT a.* FROM money_attempts a JOIN relay_jobs j ON j.id=a.event_id '
            'AND j.owner=a.user_id WHERE j.id=?',
            (job,),
        ).fetchone()
        if row:
            settle(db, row, status, actual_ms)
