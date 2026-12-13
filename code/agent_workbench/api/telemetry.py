"""Request traces retain timings and identifiers, never user text, headers or provider exceptions."""
from collections import Counter
from contextlib import contextmanager, closing
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
from time import perf_counter
from uuid import uuid4

from anyio import to_thread
from fastapi import APIRouter, HTTPException, Request
from platform_auth import PUBLIC_GUEST, principal

_active = ContextVar("workbench_trace", default=None)
_started = ContextVar("workbench_started", default=None)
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
            if _started.get() is not None:
                item["start_ms"] = round((start - _started.get()) * 1000, 2)
            tokens = fields.get("tokens")
            if isinstance(tokens, int) and tokens >= 0:
                item["tokens"] = tokens
            if name == "knowledge.citations":
                for key in ("claim_count", "unsupported_count", "citation_coverage"):
                    if type(fields.get(key)) in (int, float):
                        item[key] = fields[key]
            if "source_ids" in fields:
                item["source_ids"] = [s for s in fields["source_ids"] if isinstance(s,str) and _identifier.fullmatch(s)][:12]
            if isinstance(fields.get("code"), str) and _identifier.fullmatch(fields["code"]):
                item["code"] = fields["code"]
            if name == "rag.rerank_fallback":
                record["degraded"] = True
                item["status"] = "degraded"
            else:
                item["status"] = "error" if item.get("code") else "ok"
            record["spans"].append(item)


def trace_error(code):
    record = _active.get()
    if record is not None and _identifier.fullmatch(code):
        record["error"] = code


def trace_outcome(outcome, *, run_id=None, task_id=None, degraded=False):
    """Only structured identifiers and application outcomes go into the Trace."""
    record = _active.get()
    if record is None:
        return
    for key, value in (("business_outcome", outcome), ("run_id", run_id), ("task_id", task_id)):
        if isinstance(value, str) and _identifier.fullmatch(value):
            record[key] = value
    if degraded:
        record["degraded"] = True


def knowledge_event(event, data):
    record = _active.get()
    if record is None:
        return
    if data.get("rerank_degraded"):
        record["degraded"] = True
    if event == "error":
        trace_error(data.get("code") or "KNOWLEDGE_RUN_FAILED")
        trace_outcome("error")
    elif event == "final":
        trace_outcome("refused" if data.get("refused") else "completed")
    # Progress, index counts and retrieval snippets are not answer text.
    if ((event == "final" and data.get("answer")) or (event == "delta" and data.get("text"))):
        if _started.get() is not None:
            record.setdefault("first_token_ms", round((perf_counter() - _started.get()) * 1000, 2))
            record.setdefault("first_token_event", event)


def current_id():
    return _active.get()["id"]


def _finalize(ident, record, status, endpoint):
    record.update(endpoint=endpoint, status=status,
                  elapsed_ms=round((perf_counter()-_started.get())*1000, 2))
    if not record["error"] and status >= 400:
        record["error"] = f"HTTP_{status}"
    if status == 429:
        record["business_outcome"] = "quota_exceeded"
    elif status >= 400 or record["error"]:
        record.setdefault("business_outcome", "error")
    elif endpoint.endswith("/stream"):
        record.setdefault("business_outcome", "disconnected")
    else:
        record.setdefault("business_outcome", "completed")
    save_trace(ident, record)


def detach_studio(task_id):
    """The producer, not the potentially disconnected SSE subscriber, finishes this Trace."""
    record = _active.get()
    record["task_id"] = task_id
    record["_detached"] = True


def finish_studio(ident):
    record = _active.get()
    _finalize(ident, {k: v for k, v in record.items() if k != "_detached"}, 200, "/api/studio/tasks/stream")


class TraceMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/") or path.startswith(("/api/auth/", "/api/observability/", "/api/health")):
            return await self.app(scope, receive, send)
        record = {"id": uuid4().hex, "started_at": datetime.now(timezone.utc).isoformat(),
                  "spans": [], "error": None, "degraded": False}
        token = _active.set(record)
        timer = _started.set(perf_counter())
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
            try:
                ident = scope.get("state", {}).get("principal")
                if ident and not record.get("_detached"):
                    endpoint = getattr(scope.get("route"), "path", "unmatched")
                    # A quota denial can precede route dispatch. Never store a raw private URL.
                    if endpoint == "unmatched" and path in ("/api/knowledge/stream", "/api/studio/tasks/stream"):
                        endpoint = path
                    await to_thread.run_sync(_finalize, ident, record, status, endpoint)
            finally:
                _active.reset(token)
                _started.reset(timer)


def save_trace(ident, record):
    try:
        with closing(db()) as conn, conn:
            conn.execute("INSERT INTO traces VALUES (?,?,?,?)",
                         (record["id"], ident.tenant, ident.username, json.dumps(record)))
            conn.execute("DELETE FROM traces WHERE rowid <= (SELECT max(rowid) FROM traces) - 10000")
    except (OSError, sqlite3.Error):
        logging.getLogger("workbench").warning("trace persistence unavailable")


def _recent(user):
    with closing(db()) as conn:
        rows = conn.execute("SELECT data FROM traces WHERE tenant=? AND (owner=? OR ?='admin') ORDER BY rowid DESC LIMIT 100",
                            (user.tenant, user.username, user.role)).fetchall()
    return [json.loads(row[0]) for row in rows]


@router.get("/traces")
def traces(request: Request):
    return {"items": _recent(principal(request))}


@router.get("/traces/{trace_id}")
def detail(trace_id: str, request: Request):
    user = principal(request)
    with closing(db()) as conn:
        row = conn.execute("SELECT data FROM traces WHERE id=? AND tenant=? AND (owner=? OR ?='admin')",
                           (trace_id, user.tenant, user.username, user.role)).fetchone()
    if row is None:
        raise HTTPException(404, "未找到该请求的记录。")
    return json.loads(row[0])


def aggregate(rows):
    def percentile(values):
        return sorted(values)[math.ceil(len(values) * .95) - 1] if values else None

    def numbers(key):
        return [r[key] for r in rows if type(r.get(key)) in (int, float)]

    durations, first = numbers("elapsed_ms"), numbers("first_token_ms")
    count = len(rows)
    outcomes = Counter(r.get("business_outcome", "unknown") for r in rows)
    failure = {"error", "failed", "quota_exceeded", "stopped:tool_failure", "stopped:model_failure"}
    errors = sum(bool(r.get("error")) or r.get("status", 0) >= 400 or r.get("business_outcome") in failure
                 for r in rows)
    measured = [r["degraded"] for r in rows if isinstance(r.get("degraded"), bool)]
    return {"count": count, "p95_ms": percentile(durations), "errors": errors,
            "error_rate": errors / count if count else None, "outcomes": dict(outcomes),
            "first_token_count": len(first), "first_token_p95_ms": percentile(first),
            "degradation_count": len(measured), "degradation_rate": sum(measured) / len(measured) if measured else None}


@router.get("/metrics")
def metrics(request: Request):
    return aggregate(_recent(principal(request)))


@router.get("/evaluation")
def evaluation():
    if not report_path.exists():
        return {"available": False}
    return {"available": True, "report": json.loads(report_path.read_text(encoding="utf-8"))}


@router.get("/public-summary")
def public_summary(include_metrics: bool = False):
    # Only publish aggregated fixture metrics and request counts for the reserved guest identity.
    result = evaluation()
    if result["available"]:
        report = result["report"]
        result = {"available": True, "report": {"executed_at": report["executed_at"], "summary": report["summary"]}}
    recent = _recent(PUBLIC_GUEST)
    stats = aggregate(recent)
    timings = [r["elapsed_ms"] for r in recent if type(r.get("elapsed_ms")) in (int, float)]
    average = round(sum(timings) / len(timings), 2) if timings else None
    response = {"evaluation": result, "requests": {"count": stats["count"], "errors": stats["errors"],
                                                    "average_ms": average}}
    if include_metrics:
        response["metrics"] = stats
    return response
