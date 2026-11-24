"""Import the worker's local outbox. Its cursor advances in the diagnostic insert transaction."""

import json
import logging
import sqlite3

from .diagnostics import save


def collect(db, job, folder, now):
    spool = folder / "upstream-events.jsonl"
    if not spool.is_file():
        return True
    row = db.execute(
        "SELECT j.*,u.username,k.name AS key_name,COALESCE(o.offset,0) AS offset "
        "FROM relay_jobs j JOIN users u ON u.id=j.owner LEFT JOIN key_library k ON k.id=j.key_id "
        "LEFT JOIN relay_diagnostic_offsets o ON o.job=j.id WHERE j.id=?", (job,)
    ).fetchone()
    if row is None:
        return True
    try:
        with spool.open("rb") as src:
            src.seek(row["offset"])
            offset = src.tell()
            for line in src:
                if not line.endswith(b"\n"):
                    break
                item = json.loads(line)
                stage = item["stage"]
                production = dict(route="relay", application=row["application"], provider=row["provider"],
                                  key_name=row["key_name"] or "", key_id=row["key_id"], model=row["model"],
                                  usage_event_id=job, stage=stage, attempts=item["attempts"], scope=item.get("scope", "operation"),
                                  upstream_request_id=item.get("upstream_request_id", ""))
                event = dict(event_id=item["event_id"], at=item["at"], kind="provider", operation=stage,
                             duration_ms=item["duration_ms"], status=item.get("status", 0),
                             outcome="success" if item["category"] == "none" else "error",
                             category=item["category"], application=row["application"], production=production)
                save(db, row["owner"], row["username"], "relay", event, now)
                offset += len(line)
            if offset != row["offset"]:
                db.execute("INSERT INTO relay_diagnostic_offsets(job,offset) VALUES(?,?) "
                           "ON CONFLICT(job) DO UPDATE SET offset=excluded.offset", (job, offset))
        return True
    except (OSError, ValueError, KeyError, sqlite3.Error):
        logging.getLogger(__name__).warning("Unable to import relay diagnostics for job %s", job)
        return False


def flush(auth, job, folder):
    try:
        spool = folder / "upstream-events.jsonl"
        if not spool.is_file():
            return
        with auth.store.connect() as db:
            row = db.execute("SELECT offset FROM relay_diagnostic_offsets WHERE job=?", (job,)).fetchone()
        if row and row[0] == spool.stat().st_size:
            return
        with auth.store.connect(write=True) as db:
            collect(db, job, folder, auth.now())
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("Relay diagnostics deferred for job %s", job)
