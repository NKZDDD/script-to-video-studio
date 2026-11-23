"""Link Batch execution diagnostics to the original generation attempt."""
import json


def record(db, uid, event, *, backfill=False):
    production = event.get('production') or {}
    usage_id = production.get('usage_event_id')
    stage = production.get('stage')
    if (not usage_id or production.get('application') != 'batch'
            or event.get('application') not in (None, '', 'batch')
            or event.get('kind') != 'provider' or event.get('outcome') != 'error'
            or event.get('operation') != stage or stage not in ('submit', 'query', 'download', 'request')
            or production.get('result_state') == 'not_submitted'):
        return
    status = event.get('status', 0)
    wire_status = production.get('http_status', 0)
    http_error = (wire_status == status or
                  (not wire_status and event.get('category') in ('http', 'authentication')))
    accepted = bool(production.get('task_id')) or production.get('result_state') == 'pending' or stage == 'download'
    rejected = (stage == 'submit' and not accepted and 400 <= status < 500
                and status not in (408, 409, 425) and http_error)
    db.execute('''INSERT INTO batch_usage_errors(user_id,event_id,rejected,awaiting_result)
                  VALUES(?,?,?,?) ON CONFLICT(user_id,event_id) DO UPDATE SET
                  rejected=MAX(rejected,excluded.rejected),
                  awaiting_result=MAX(awaiting_result,excluded.awaiting_result)''',
               (uid, usage_id, rejected, accepted))
    if not backfill:
        from .quota import reconcile
        reconcile(db, uid, usage_id)


def initialize(db):
    # Called in one write transaction, including the one-time historical backfill.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batch_usage_errors'").fetchone():
        db.execute('''CREATE TABLE batch_usage_errors(
            user_id TEXT NOT NULL, event_id TEXT NOT NULL, rejected INTEGER NOT NULL,
            awaiting_result INTEGER NOT NULL, PRIMARY KEY(user_id,event_id)) WITHOUT ROWID''')
        for row in db.execute("""SELECT user_id,payload FROM request_diagnostics WHERE
                source='client' AND kind='provider' AND outcome='error' AND user_id IS NOT NULL
                AND json_extract(payload,'$.production.usage_event_id') != ''"""):
            record(db, row['user_id'], json.loads(row['payload']), backfill=True)
    db.execute("""CREATE VIEW IF NOT EXISTS reconciled_usage AS
        SELECT r.*, json_extract(r.payload,'$.status') AS reported_status,
            CASE WHEN e.event_id IS NULL OR json_extract(r.payload,'$.status') IN ('completed','failed')
                 THEN json_extract(r.payload,'$.status')
                 WHEN e.awaiting_result OR COALESCE(json_extract(r.payload,'$.task_id'),'') != ''
                 THEN 'pending'
                 WHEN e.rejected THEN 'failed'
                 WHEN json_extract(r.payload,'$.status')='pending' THEN 'pending'
                 ELSE 'unknown' END AS status,
            CASE WHEN json_extract(r.payload,'$.status')='completed' THEN 0
                 WHEN e.event_id IS NOT NULL OR json_extract(r.payload,'$.status')='failed' THEN 1
                 ELSE 0 END AS execution_failed
        FROM usage_reports r LEFT JOIN batch_usage_errors e ON e.user_id=r.user_id AND e.event_id=r.event_id
            AND COALESCE(json_extract(r.payload,'$.application'),'') IN ('batch','')""")
