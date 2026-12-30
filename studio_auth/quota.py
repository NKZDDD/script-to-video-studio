"""Generation reservations and exclusive allowances shared by Studio and Batch."""
from uuid import uuid4

from .service import AuthError

SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_groups(
    owner TEXT PRIMARY KEY REFERENCES users(id), mode TEXT NOT NULL, base INTEGER,
    bonus INTEGER NOT NULL, bonus_day INTEGER NOT NULL, epoch TEXT NOT NULL, revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quota_shares(
    child TEXT PRIMARY KEY REFERENCES team_members(child_id) ON DELETE CASCADE,
    base INTEGER NOT NULL, bonus INTEGER NOT NULL, bonus_day INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS quota_attempts(
    user_id TEXT NOT NULL, event_id TEXT NOT NULL, application TEXT NOT NULL,
    owner TEXT NOT NULL, cycle TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(user_id,event_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS quota_held ON quota_attempts(user_id,event_id) WHERE state='held';
-- Open reservations only. Keep the legacy six-column ledger readable on rollback.
CREATE TABLE IF NOT EXISTS quota_opened(
    user_id TEXT NOT NULL,event_id TEXT NOT NULL,created INTEGER NOT NULL,
    PRIMARY KEY(user_id,event_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quota_totals(
    owner TEXT NOT NULL, cycle TEXT NOT NULL, user_id TEXT NOT NULL,
    held INTEGER NOT NULL DEFAULT 0, spent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(owner,cycle,user_id)) WITHOUT ROWID;
"""


def day_number(now):
    return (now + 8 * 3600) // 86400


def owner_of(db, uid):
    row = db.execute('SELECT owner_id FROM team_members WHERE child_id=?', (uid,)).fetchone()
    return row[0] if row else uid


def policy(db, owner):
    row = db.execute('SELECT * FROM quota_groups WHERE owner=?', (owner,)).fetchone()
    return dict(row) if row else dict(owner=owner, mode='manual', base=None, bonus=0,
                                      bonus_day=-1, epoch='initial', revision='initial')


def write_policy(db, group):
    group['revision'] = uuid4().hex
    db.execute('INSERT OR REPLACE INTO quota_groups VALUES(:owner,:mode,:base,:bonus,:bonus_day,:epoch,:revision)', group)


def bonus_today(config, day):
    return config['bonus'] if config['bonus_day'] == day else 0


def group_balances(db, owner, user_ids, now):
    """Read one consistent set of group counters for the requested members."""
    group = policy(db, owner)
    day = day_number(now)
    cycle = group['epoch'] + (f'/{day}' if group['mode'] == 'daily' else '')
    rows = db.execute('SELECT user_id,held,spent FROM quota_totals WHERE owner=? AND cycle=?', (owner, cycle))
    usage = {row[0]: (row[1], row[2]) for row in rows}
    group_used = sum(a+b for a,b in usage.values())
    shares = db.execute('SELECT s.* FROM quota_shares s JOIN team_members t ON t.child_id=s.child WHERE t.owner_id=?', (owner,))
    exclusive = recurring = 0
    allocations = {}
    for row in shares:
        extra = bonus_today(row, day)
        exclusive += max(0, row['base'] + extra - sum(usage.get(row['child'], (0, 0))))
        recurring += row['base']
        allocations[row['child']] = (row['base'], extra)
    capacity = group['base']
    if capacity is not None:
        capacity += bonus_today(group, day)
    free = None if capacity is None else capacity - group_used - exclusive
    # Today's group top-up expires at midnight and cannot fund a recurring share.
    allocatable = None if capacity is None else max(0, min(free, group['base'] - recurring))
    default_share = (None if capacity is None else 0, 0)
    common = dict(owner=owner, cycle=cycle, version=owner+'/'+group['revision']+'/'+str(day),
                  mode=group['mode'], free=free, allocatable=allocatable, capacity=capacity, recurring=recurring, group_used=group_used)
    result = {}
    for uid in user_ids:
        held, spent = usage.get(uid, (0, 0))
        is_child = uid != owner
        base, extra = allocations.get(uid, default_share) if is_child else (group['base'], bonus_today(group, day))
        remaining = free
        if is_child and base is not None:
            remaining = max(0, base + extra - held - spent)
            if capacity is not None:
                remaining = min(remaining, max(0, capacity - group_used))
        result[uid] = dict(common, child=is_child, base=base, extra=extra, remaining=remaining,
                           held=held, spent=spent)
    return result


def balance(db, uid, now):
    return group_balances(db, owner_of(db, uid), [uid], now)[uid]


def change(db, uid, now, body):
    before = balance(db, uid, now)
    if body.version != before['version']:
        raise AuthError(409, 'quota_changed', '额度或归属已更新，请重新打开额度核对')
    owner = before['owner']
    group = policy(db, owner)
    base, extra, day = before['base'], before['extra'], day_number(now)
    if body.action == 'add':
        if body.amount is None or body.amount < 1 or base is None:
            raise AuthError(422, 'invalid_quota', '请先设置有限额度，再输入追加次数')
        if group['mode'] == 'daily':
            extra += body.amount
        else:
            base += body.amount
    else:
        base = body.amount
        if before['child']:
            if body.mode != group['mode'] or (base is None and group['base'] is not None):
                raise AuthError(422, 'invalid_share', '子账号沿用主账号周期，有限组内请填写专属次数')
        elif body.mode != group['mode']:
            # A change of cadence starts a new accounting period for the entire group.
            group.update(mode=body.mode, epoch=uuid4().hex)
            extra = 0
            db.execute('UPDATE quota_shares SET bonus=0 WHERE child IN (SELECT child_id FROM team_members WHERE owner_id=?)', (owner,))
        if base is None:
            extra = 0
    if before['child']:
        if base is None:
            db.execute('DELETE FROM quota_shares WHERE child=?', (uid,))
        else:
            db.execute('INSERT OR REPLACE INTO quota_shares VALUES(?,?,?,?)', (uid, base, extra, day))
    else:
        group.update(base=base, bonus=extra, bonus_day=day)
    write_policy(db, group)
    after = balance(db, uid, now)
    if group['base'] is not None and (after['free'] < 0 or after['recurring'] > group['base']):
        raise AuthError(409, 'insufficient_group_quota', '组额度不足以覆盖已使用、预留和专属份额，请减少分配或先增加组额度')
    return after


def reserve(db, uid, application, event_id, now):
    old = db.execute('SELECT application,state FROM quota_attempts WHERE user_id=? AND event_id=?', (uid, event_id)).fetchone()
    if old:
        if old['application'] != application or old['state'] != 'held':
            raise AuthError(409, 'quota_event_closed', '该次申请已结算或所属应用不同，请检查原任务')
        return
    info = balance(db, uid, now)
    if info['remaining'] is None:
        return
    # A client that lost the reservation response can report "not sent" first.
    # A late reservation must not recreate a hold for that finished event.
    if db.execute('SELECT 1 FROM usage_reports WHERE user_id=? AND event_id=?',
                  (uid, event_id)).fetchone():
        raise AuthError(409, 'quota_event_closed', '该次申请已有用量记录，请检查原任务')
    if info['remaining'] <= 0:
        raise AuthError(409, 'quota_exhausted', '当前账号可用生成次数为 0，请联系管理员或主账号追加；任务尚未提交')
    db.execute("INSERT INTO quota_attempts VALUES(?,?,?,?,?,'held')", (uid, event_id, application, info['owner'], info['cycle']))
    db.execute("INSERT INTO quota_opened VALUES(?,?,?)", (uid, event_id, now))
    db.execute('INSERT INTO quota_totals(owner,cycle,user_id,held) VALUES(?,?,?,1) '
               'ON CONFLICT(owner,cycle,user_id) DO UPDATE SET held=held+1', (info['owner'], info['cycle'], uid))


def settle(db, uid, application, event_id, status):
    """Close a limited attempt once, against the original team and cycle."""
    if status not in ('failed', 'completed'):
        return
    attempt = db.execute("SELECT owner,cycle,application FROM quota_attempts WHERE user_id=? AND event_id=? AND state='held'",
                         (uid, event_id)).fetchone()
    if not attempt or attempt['application'] != application:
        return
    closed = db.execute("UPDATE quota_attempts SET state=? WHERE user_id=? AND event_id=? AND state='held'",
                        (status, uid, event_id))
    if not closed.rowcount:
        return
    db.execute("DELETE FROM quota_opened WHERE user_id=? AND event_id=?", (uid, event_id))
    db.execute('UPDATE quota_totals SET held=held-1,spent=spent+? WHERE owner=? AND cycle=? AND user_id=?',
               (int(status == 'completed'), attempt['owner'], attempt['cycle'], uid))


def reconcile(db, uid, event_id):
    from . import billing
    billing.reconcile(db, uid, event_id)
    row = db.execute("""SELECT status,json_extract(payload,'$.application') AS app
                        FROM reconciled_usage WHERE user_id=? AND event_id=?
                        AND json_extract(payload,'$.resumed')=0""", (uid, event_id)).fetchone()
    if row:
        settle(db, uid, row['app'], event_id, billing.confirmed_status(db, uid, event_id, row['status']))
