"""Owner-scoped directory living beside LangGraph's SQLite/Postgres checkpoints."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat()


def setup(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS incident_runs (
        thread_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL,
        key_hash TEXT, request_hash TEXT, preset_id TEXT NOT NULL, mode TEXT NOT NULL,
        provider TEXT NOT NULL, status TEXT NOT NULL, graph_status TEXT NOT NULL,
        stop_reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (tenant, owner, key_hash))""")
    for suffix, fields in (("recent", ""), ("state", "status,")):
        conn.execute(f"""CREATE INDEX IF NOT EXISTS incident_runs_{suffix}
            ON incident_runs (tenant, owner, {fields} updated_at DESC, thread_id DESC)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS incident_comparisons (
        tenant TEXT NOT NULL, owner TEXT NOT NULL, comparison_id TEXT NOT NULL,
        single_run_id TEXT NOT NULL, multi_run_id TEXT NOT NULL, evidence_snapshot_id TEXT NOT NULL,
        preset_id TEXT NOT NULL, provider TEXT NOT NULL, retry_budget INTEGER NOT NULL,
        single_report TEXT, multi_report TEXT, created_at TEXT NOT NULL,
        PRIMARY KEY (tenant, owner, comparison_id))""")


class Directory:
    """One insert claims a key before any external work, even on competing workers."""

    fields = "thread_id, preset_id, mode, provider, status, graph_status, stop_reason, created_at, updated_at"

    def __init__(self, saver, who):
        self.conn = saver.conn
        self.sqlite = isinstance(self.conn, sqlite3.Connection)
        self.scope = (who.tenant, who.username)

    def execute(self, sql, *parameters):
        if not self.sqlite:
            sql = sql.replace("?", "%s")
        cursor = self.conn.execute(sql, parameters)
        if self.sqlite and cursor.description is None and self.conn.in_transaction:
            self.conn.commit()
        return cursor

    def rows(self, conditions, *parameters, fields=None):
        cursor = self.execute(
            f"SELECT {fields or self.fields} FROM incident_runs WHERE tenant=? AND owner=? " + conditions,
            *self.scope, *parameters,
        )
        if self.sqlite:
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]
        return cursor.fetchall()

    def lookup(self, run_id):
        rows = self.rows("AND thread_id=?", str(run_id))
        return rows[0] if rows else None

    def claim(self, body, key_hash, request_hash, run_id=None):
        run_id = str(run_id or uuid4())
        timestamp = now()
        inserted = self.execute(
            """INSERT INTO incident_runs
               (tenant,owner,thread_id,key_hash,request_hash,preset_id,mode,provider,status,graph_status,
                created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,'running','running',?,?)
               ON CONFLICT DO NOTHING""",
            *self.scope, run_id, key_hash, request_hash, body["preset_id"], body["mode"], body["provider"],
            timestamp, timestamp,
        ).rowcount
        if inserted:
            return run_id, True
        rows = self.rows("AND (thread_id=? OR key_hash=?)", run_id, key_hash, fields="thread_id,request_hash")
        if len(rows) != 1 or rows[0]["request_hash"] != request_hash:
            raise KeyConflict
        return rows[0]["thread_id"], False

    def comparison(self, comparison_id):
        cursor = self.execute(
            """SELECT comparison_id, single_run_id, multi_run_id, evidence_snapshot_id,
                      preset_id, provider, retry_budget, single_report, multi_report, created_at
               FROM incident_comparisons WHERE tenant=? AND owner=? AND comparison_id=?""",
            *self.scope, str(comparison_id),
        )
        row = cursor.fetchone()
        if not row:
            return None
        if self.sqlite:
            row = dict(zip([column[0] for column in cursor.description], row))
        for mode in ("single", "multi"):
            report = row.pop(mode + "_report")
            row[mode] = json.loads(report) if report else None
        single = row["single"] or {}
        row["evidence_hash"] = single.get("evidence_hash")
        row["shared"] = single.pop("shared", None)
        return row

    def reserve_comparison(self, params):
        if params["mode"] == "single":
            self.execute(
                """INSERT INTO incident_comparisons
                   (tenant,owner,comparison_id,single_run_id,multi_run_id,evidence_snapshot_id,
                    preset_id,provider,retry_budget,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                *self.scope, params["comparison_id"], str(uuid4()), str(uuid4()), str(uuid4()),
                params["preset_id"], params["provider"], params["retry_budget"], now(),
            )
        return self.comparison(params["comparison_id"])

    def record_report(self, comparison_id, mode, report):
        # Freeze the generated recommendation's score, even if a human later edits it.
        column = {"single": "single_report", "multi": "multi_report"}[mode]
        self.execute(
            f"""UPDATE incident_comparisons SET {column}=?
                WHERE tenant=? AND owner=? AND comparison_id=? AND {column} IS NULL""",
            json.dumps(report), *self.scope, str(comparison_id),
        )

    def cancel(self, run_id):
        return self.execute(
            """UPDATE incident_runs SET status='cancelled',graph_status='cancelled',
               stop_reason='user_cancelled',updated_at=? WHERE tenant=? AND owner=? AND thread_id=?
               AND status IN ('running','pending')""",
            now(), *self.scope, str(run_id),
        ).rowcount == 1

    def publish(self, run_id, values):
        state = values["status"]
        if state in ("running", "reviewing", "cancelled"):
            return
        status = {"stopped": "failed", "rejected": "completed"}.get(state, state)
        # A late checkpoint may repair a failed projection, but cannot undo an approval.
        allowed = {
            "pending": "status IN ('running','failed')",
            "failed": "status IN ('running','pending')",
            "completed": "status IN ('running','pending','failed')",
        }[status]
        self.execute(
            f"""UPDATE incident_runs SET status=?,graph_status=?,stop_reason=?,updated_at=?
                WHERE tenant=? AND owner=? AND thread_id=? AND {allowed}""",
            status, state, values.get("stop_reason"), now(), *self.scope, str(run_id),
        )

    def stale_runs(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        return self.rows("AND status='running' AND updated_at<? ORDER BY updated_at LIMIT 10", cutoff)

    def page(self, status, limit, offset):
        where = "AND status=?" if status else ""
        args = (status,) if status else ()
        rows = self.rows(where + " ORDER BY updated_at DESC, thread_id DESC LIMIT ? OFFSET ?",
                         *args, limit + 1, offset)
        return {"items": rows[:limit], "has_more": len(rows) > limit}


class KeyConflict(Exception):
    pass
