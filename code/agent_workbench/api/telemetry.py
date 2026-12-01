"""Request traces retain timings and identifiers, never user text, headers or provider exceptions."""
from contextlib import contextmanager, closing
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from time import perf_counter
from uuid import uuid4

from anyio import to_thread
from fastapi import APIRouter, Request
from platform_auth import PUBLIC_GUEST, principal

_active = ContextVar("workbench_trace", default=None)
router = APIRouter(prefix="/api/observability")
report_path = Path(__file__).resolve().parents[1] / "evaluation" / "results.json"
_identifier = re.compile(r"[a-zA-Z0-9_./:-]{1,128}\Z")


def db():
    root = Path(os.environ.get("WORKBENCH_STATE_DIR", Path(__file__).with_name(".state")))
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "trace.sqlite3", timeout=2)
    conn.execute("""CREATE TABLE IF NOT EXISTS traces (
        id TEXT PRIMARY KEY, tenant TEXT NOT NULL, owner TEXT NOT NULL, data TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS trace_owner ON traces(tenant,owner)")
    return conn


@contextmanager
def span(kind, name):
    fields = {}
    start = perf_counter()
    try:
        yield fields
    except Exception:
        fields["code"] = "OPERATION_FAILED"
        raise
    finally:
        record = _active.get()
        if record is not None and len(record["spans"]) < 80:
            item = {"kind": kind, "name": name, "elapsed_ms": round((perf_counter()-start)*1000, 2)}
            tokens = fields.get("tokens")
            if isinstance(tokens, int) and tokens >= 0:
                item["tokens"] = tokens
            if "source_ids" in fields:
                item["source_ids"] = [s for s in fields["source_ids"] if isinstance(s,str) and _identifier.fullmatch(s)][:12]
            if isinstance(fields.get("code"), str) and _identifier.fullmatch(fields["code"]):
                item["code"] = fields["code"]
            record["spans"].append(item)


def trace_error(code):
    record = _active.get()
    if record is not None and _identifier.fullmatch(code):
        record["error"] = code


class TraceMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/") or path.startswith(("/api/auth/", "/api/observability/", "/api/health")):
            return await self.app(scope, receive, send)
        record = {"id": uuid4().hex, "started_at": datetime.now(timezone.utc).isoformat(), "spans": [], "error": None}
        token = _active.set(record)
        start = perf_counter()
        status = 500

        async def observed(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", []).append((b"x-trace-id", record["id"].encode("ascii")))
            await send(message)

        try:
            await self.app(scope, receive, observed)
        finally:
            _active.reset(token)
            ident = scope.get("state", {}).get("principal")
            if ident:
                route = scope.get("route")
                record.update(endpoint=getattr(route, "path", "unmatched"), status=status,
                              elapsed_ms=round((perf_counter()-start)*1000, 2))
                if not record["error"] and status >= 400:
                    record["error"] = f"HTTP_{status}"
                await to_thread.run_sync(save_trace, ident, record)


def save_trace(ident, record):
    try:
        with closing(db()) as conn, conn:
            conn.execute("INSERT INTO traces VALUES (?,?,?,?)",
                         (record["id"], ident.tenant, ident.username, json.dumps(record)))
            conn.execute("DELETE FROM traces WHERE rowid <= (SELECT max(rowid) FROM traces) - 10000")
    except (OSError, sqlite3.Error):
        logging.getLogger("workbench").warning("trace persistence unavailable")


@router.get("/traces")
def traces(request: Request):
    user = principal(request)
    with closing(db()) as conn:
        rows = conn.execute("SELECT data FROM traces WHERE tenant=? AND (owner=? OR ?='admin') ORDER BY rowid DESC LIMIT 100",
                            (user.tenant, user.username, user.role)).fetchall()
    return {"items": [json.loads(row[0]) for row in rows]}


@router.get("/evaluation")
def evaluation():
    if not report_path.exists():
        return {"available": False}
    return {"available": True, "report": json.loads(report_path.read_text(encoding="utf-8"))}


@router.get("/public-summary")
def public_summary():
    # Only publish aggregated fixture metrics and request counts for the reserved guest identity.
    result = evaluation()
    if result["available"]:
        report = result["report"]
        result = {"available": True, "report": {"executed_at": report["executed_at"], "summary": report["summary"]}}
    with closing(db()) as conn:
        count, errors, average = conn.execute("""
            SELECT count(*), count(CASE WHEN json_extract(data, '$.error') IS NOT NULL THEN 1 END),
                   round(avg(json_extract(data, '$.elapsed_ms')), 2)
            FROM (SELECT data FROM traces WHERE tenant=? AND owner=? ORDER BY rowid DESC LIMIT 100)
            """, (PUBLIC_GUEST.tenant, PUBLIC_GUEST.username)).fetchone()
    return {"evaluation": result, "requests": {"count": count, "errors": errors, "average_ms": average}}
