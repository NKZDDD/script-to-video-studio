"""Admin review of independent evidence. No mutation of money, quota or sessions."""
from collections import Counter
import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import Field

from .admin import WEB, Body, current
from .service import AuthError
from .store import application_for_flavor
from .version_stats import classify

router = APIRouter()
APP = Literal['studio', 'batch', '']
CATEGORIES = {
    'conflict': '终态冲突', 'amount': '扣款与锁定价格不符', 'details': '计价项目不一致',
    'duplicate': '同号多笔成功', 'quota': '次数仍预留', 'duration': '成片时长待核实',
    'held': '金额长时间预留', 'missing': '用量未回传', 'pending': '结果长时间未确认',
    'undated': '旧版次数预留无时间记录',
    'unpriced': '托管成功缺金额记录', 'build': '版本或构建待核实',
}
REVIEWS = {'open': '待复核', 'checked': '已核对', 'expected': '正常差异', 'followup': '跟进中'}


@router.get('/admin/reconciliation.js')
def javascript():
    return FileResponse(WEB/'reconciliation.js', media_type='text/javascript')


@router.get('/admin/reconciliation.css')
def stylesheet():
    return FileResponse(WEB/'reconciliation.css', media_type='text/css')


# Match by employee and original attempt, including late receipts. Device
# observations have a separate namespace and are never evidence of a charge.
FACTS = """
WITH recent(uid,eid) AS (
 SELECT user_id,event_id FROM money_attempts WHERE created>=:since
 UNION SELECT user_id,event_id FROM usage_reports WHERE received_at>=:since
 UNION SELECT q.user_id,q.event_id FROM quota_attempts q
 LEFT JOIN quota_opened f USING(user_id,event_id)
 WHERE q.state='held' AND (f.created>=:since OR f.created IS NULL)
 AND NOT EXISTS (SELECT 1 FROM usage_reports r WHERE r.user_id=q.user_id AND r.event_id=q.event_id)
 AND NOT EXISTS (SELECT 1 FROM money_attempts m WHERE m.user_id=q.user_id AND m.event_id=q.event_id)
 AND NOT EXISTS (SELECT 1 FROM relay_jobs j WHERE j.owner=q.user_id AND j.id=q.event_id)
 UNION SELECT owner,id FROM relay_jobs WHERE updated>=:since AND state IN ('ready','failed','unknown')
)
SELECT u.username, t.uid,t.eid,
       m.state money,m.funded,m.rate,m.units,m.actual_ms,m.charged,COALESCE(m.created,o.created) created,
       m.application mapp,m.provider mp,m.model mm,m.kind mk,
       q.state quota,q.application qapp,
       j.state relay,j.updated,j.application japp,j.provider jp,j.model jm,
       r.received_at,
       (SELECT status FROM reconciled_usage x WHERE x.user_id=t.uid AND x.event_id=t.eid) usage,
       json_extract(r.payload,'$.application') app,json_extract(r.payload,'$.model') model,
       json_extract(r.payload,'$.provider') provider,json_extract(r.payload,'$.kind') kind,
       json_extract(r.payload,'$.source') source,json_extract(r.payload,'$.resumed') resumed,
       json_extract(r.payload,'$.key_id') key_id,json_extract(r.payload,'$.task_id') task_id
 FROM recent t JOIN users u ON u.id=t.uid
 LEFT JOIN money_attempts m ON m.user_id=t.uid AND m.event_id=t.eid
 LEFT JOIN quota_opened o ON o.user_id=t.uid AND o.event_id=t.eid
 LEFT JOIN quota_attempts q ON q.user_id=t.uid AND q.event_id=t.eid
 LEFT JOIN relay_jobs j ON j.owner=t.uid AND j.id=t.eid
 LEFT JOIN usage_reports r ON r.user_id=t.uid AND r.event_id=t.eid
"""

# No generated URLs, user prompts, secrets or raw request bodies. Only the Key
# library identifier is used for grouping, including grants shared across users.
DIRECT = """
 SELECT u.username, r.event_id, r.received_at,
        json_extract(r.payload,'$.application') app,
        json_extract(r.payload,'$.provider') provider,
        json_extract(r.payload,'$.key_id') key_id,
        json_extract(r.payload,'$.task_id') task_id,
        json_extract(r.payload,'$.status') status,
        m.state money,m.charged,m.funded
 FROM usage_reports r JOIN users u ON r.user_id=u.id
 LEFT JOIN money_attempts m ON m.user_id=r.user_id AND m.event_id=r.event_id
 WHERE r.received_at>=:since AND json_extract(r.payload,'$.source')='managed'
   AND NOT json_extract(r.payload,'$.resumed') AND json_extract(r.payload,'$.key_id')<>''
   AND json_extract(r.payload,'$.task_id')<>'' AND json_extract(r.payload,'$.task_id')<>r.event_id
   AND NOT EXISTS(SELECT 1 FROM relay_jobs j WHERE j.owner=r.user_id AND j.id=r.event_id)
"""


def flags(r, cutoff, duplicate):
    if r['quota']=='held' and not any(r[k] for k in ('created','received_at','updated')):
        return ['undated']
    states = {s for s in (r['money'],r['quota'],r['usage'],
              {'ready':'completed','failed':'failed'}.get(r['relay'])) if s in ('failed','completed')}
    found = []
    if len(states) > 1:
        found.append('conflict')
    if (len({r[k] for k in ('mapp','qapp','japp','app') if r[k]}) > 1
            or any(r[x] and r[y] and r[x]!=r[y] for x,y in (('mp','provider'),('mm','model'),('mk','kind')))):
        found.append('details')
    if duplicate and r['usage']=='completed' and r['source']=='managed' and not r['relay']:
        found.append('duplicate')
    if r['money']=='completed' and r['funded'] and r['rate'] is not None:
        expected = r['rate']*r['units']
        if r['mk']=='video' and r['actual_ms']:
            expected = min(expected, (r['rate']*r['actual_ms']+500)//1000)
        if r['mk']=='video' and not r['actual_ms']:
            found.append('duration')
        elif r['charged']!=expected:
            found.append('amount')
    if r['money']=='held':
        if r['actual_ms']==0 and r['mk']=='video':
            found.append('duration')
        elif r['funded'] and r['created']<=cutoff:
            found.append('held')
    if max(r['created'] or 0,r['received_at'] or 0,r['updated'] or 0)<=cutoff:
        if r['quota']=='held' and (states or not r['usage']):
            found.append('quota')
        if not r['usage'] and (r['money'] or r['quota'] or r['relay']):
            found.append('missing')
        elif r['usage'] and r['usage'] not in ('completed','failed'):
            found.append('pending')
        if r['usage']=='completed' and r['source']=='managed' and not r['money']:
            found.append('unpriced')
    return found


def cases(db, since, cutoff):
    duplicates = {tuple(r) for r in db.execute(
        'SELECT provider,key_id,task_id FROM (' + DIRECT + """) WHERE status='completed'
        GROUP BY provider,key_id,task_id HAVING COUNT(*)>1""", dict(since=since))}
    for r in db.execute(FACTS, dict(since=since)):
        if r['resumed']:
            continue
        codes = flags(r, cutoff, (r['provider'],r['key_id'],r['task_id']) in duplicates)
        if not codes:
            continue
        at = max(r['created'] or 0,r['received_at'] or 0,r['updated'] or 0)
        yield (r['uid'], r['eid']), dict(
            account=r['username'], app=r['mapp'] or r['app'] or r['qapp'] or r['japp'] or '',
            at=at, event_id=r['eid'], provider=r['mp'] or r['provider'] or r['jp'],
            model=r['mm'] or r['model'] or r['jm'], task_id=r['task_id'], key_id=r['key_id'],
            usage=r['usage'], money=r['money'], quota=r['quota'], relay=r['relay'],
            funded=r['funded'],charged=r['charged'], rate=r['rate'], units=r['units'],
            kind=r['mk'] or r['kind'], actual_ms=r['actual_ms'], codes=codes)
    releases = {r['flavor']:json.loads(r['payload']) for r in db.execute('SELECT * FROM client_releases')}
    builds = {(r['flavor'],r['version']):r['build_sha256'] for r in db.execute('SELECT * FROM client_builds')}
    for r in db.execute("""SELECT o.*,u.username FROM client_observations o
                           JOIN users u ON o.user_id=u.id WHERE last_seen_at>=?""", (since,)):
        state = classify(r,releases,builds)
        if state['attention'] or state['required']:
            yield (r['user_id'],r['device_hash'],r['flavor'],r['build_sha256']), dict(
                account=r['username'], app=application_for_flavor(r['flavor']),
                at=r['last_seen_at'], device=r['device_name'], version=r['version'],
                build=state['state'], codes=['build'])


@router.get('/admin/api/reconciliation')
def report(request: Request, application: APP='', days: int=Query(7,ge=1,le=90),
           hours: int=Query(24,ge=1,le=720), page: int=Query(1,ge=1,le=1000000),
           search: str=Query('',max_length=200), category: str='', review: str=''):
    current(request)
    if (category and category not in CATEGORIES) or (review and review not in REVIEWS):
        raise AuthError(422,'invalid_filter','筛选条件无效')
    auth = request.app.state.auth
    now = auth.now()
    query = search.strip().casefold()
    items, counts = [], Counter()
    with auth.store.connect() as db:
        db.execute('BEGIN')
        reviews = {r['case_id']:r for r in db.execute('SELECT * FROM reconciliation_reviews')}
        for ident, row in cases(db,now-days*86400,now-hours*3600):
            if application and row['app']!=application:
                continue
            if query and not any(query in str(row.get(k) or '').casefold()
                    for k in ('account','event_id','task_id','provider','model','device','key_id')):
                continue
            # A change in the evidence automatically reopens the case. Repeated
            # logins alone do not invalidate the same build review.
            evidence = {k:v for k,v in row.items() if k!='at'}
            key = hashlib.sha256(json.dumps([ident,evidence],sort_keys=True).encode()).hexdigest()
            reviewed = reviews.get(key)
            status = reviewed['status'] if reviewed else 'open'
            if review and review!=status:
                continue
            counts.update(row['codes'])
            if category and category not in row['codes']:
                continue
            row.update(case_id=key,review=status,revision=reviewed['revision'] if reviewed else 0,
                       actor=reviewed['actor'] if reviewed else '', reviewed_at=reviewed['at'] if reviewed else None)
            items.append(row)
    items.sort(key=lambda r:(-r['at'],r['case_id']))
    return dict(items=items[(page-1)*50:page*50], total=len(items),page=page,
                categories=CATEGORIES, reviews=REVIEWS, counts=counts, now=now)


class Review(Body):
    case_id: str = Field(pattern='^[a-f0-9]{64}$')
    revision: int = Field(ge=0)
    status: Literal['open','followup','checked','expected']


@router.post('/admin/api/reconciliation/review')
def mark(body: Review, request: Request):
    actor,_ = current(request,csrf=True)
    auth = request.app.state.auth
    with auth.store.connect(write=True) as db:
        old = db.execute('SELECT revision FROM reconciliation_reviews WHERE case_id=?',(body.case_id,)).fetchone()
        if body.revision != (old[0] if old else 0):
            raise AuthError(409,'review_changed','复核状态已变化，请刷新')
        db.execute('INSERT OR REPLACE INTO reconciliation_reviews VALUES(?,?,?,?,?)',
                   (body.case_id,body.revision+1,body.status,actor,auth.now()))
        db.execute('INSERT INTO admin_audit(at,administrator,action,target) VALUES(?,?,?,?)',
                   (auth.now(),actor,'reconciliation_review',body.case_id+' '+body.status))
    return {'ok':True}


@router.get('/admin/api/reconciliation/direct')
def direct(request: Request, days: int=Query(7,ge=1,le=90),
           provider: str=Query('',max_length=64), key_id: str=Query('',max_length=64)):
    current(request)
    auth = request.app.state.auth
    params = dict(since=auth.now()-days*86400,provider=provider,key_id=key_id)
    with auth.store.connect() as db:
        if not (provider and key_id):
            rows = db.execute("SELECT provider,key_id,COUNT(*) n FROM ("+DIRECT+
                              ") GROUP BY provider,key_id ORDER BY provider,key_id",params)
            groups = {(r['provider'],r['key_id']): dict(r) for r in rows}
            # A completely missing client report must not hide the entire Key.
            # Select display fields only; config contains credentials.
            from .provider_names import LLM_PROVIDER
            for r in db.execute("SELECT id,provider,name FROM key_library WHERE provider<>? ORDER BY provider,name",
                                (LLM_PROVIDER,)):
                group = groups.setdefault((r['provider'],r['id']),
                    dict(provider=r['provider'],key_id=r['id'],n=0))
                group['name'] = r['name']
            return dict(groups=list(groups.values()))
        rows = db.execute("SELECT * FROM ("+DIRECT+") WHERE provider=:provider AND key_id=:key_id LIMIT 10001",params)
        items = [dict(r) for r in rows]
        if len(items)>10000:
            raise AuthError(422,'too_many_orders','该 Key 在所选时段超过一万笔，请缩短时间范围')
    return dict(items=items)
