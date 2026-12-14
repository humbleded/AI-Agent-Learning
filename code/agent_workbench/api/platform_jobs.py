"""Durable import queue. Every transition and retry decision uses the SQLite record."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from functools import partial
import logging
import os
import threading
import time
from typing import Annotated
import uuid

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from platform_auth import principal
from platform_storage import database, purge_expired_memories
import rag_v2

router = APIRouter(prefix="/api/imports")
_worker = threading.Lock()
LEASE_SECONDS = 300
MAX_ATTEMPTS = 3
RETRY_SECONDS = 5
RETENTION_SECONDS = 7 * 86400
_ERRORS = {
    "INDEX_FAILED": "资料索引写入失败，请检查检索服务后重试。",
    "LEASE_EXPIRED": "导入任务超时，请重试。",
    "TENANT_CHUNK_LIMIT_EXCEEDED": "租户资料片段已达上限，请释放空间后重试。",
    "INVALID_DOCUMENT": "文档内容为空或超出限制，请修改后重新提交。",
}
_JOBS = """
SELECT i.*, r.payload_hash, r.error_code, coalesce(r.attempts,0) AS attempts,
       coalesce(r.next_retry_at,0) AS next_retry_at
FROM imports i LEFT JOIN import_runs r ON i.id=r.job_id
"""


class ImportDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=100000)

    @field_validator("title", "content")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("document cannot be empty")
        return value.strip()


def index_text(tenant, document_id, title, content, origin, write_guard=nullcontext):
    return rag_v2.get_store().put_text(tenant, document_id, title, content, origin=origin, write_guard=write_guard)


def _view(row):
    view = {key: row[key] for key in ("id", "title", "updated_at", "status", "progress", "source_id", "attempts")}
    code = row["error_code"] if row["status"] in ("failed", "queued") else None
    return {**view, "max_attempts": MAX_ATTEMPTS, "next_retry_at": row["next_retry_at"] or None,
            "error_code": code, "error": _ERRORS.get(code) or ("导入未完成，请检查原文后重试。" if row["status"] == "failed" else None),
            "retryable": row["status"] == "failed" and bool(row["content"]) and code != "INVALID_DOCUMENT"}


def _owned(conn, user, job):
    row = conn.execute(_JOBS + " WHERE i.id=? AND i.tenant=? AND i.owner=?",
                       (job, user.tenant, user.username)).fetchone()
    if row is None:
        raise HTTPException(404, "未找到导入任务。")
    return row


def _claim():
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        row = conn.execute(_JOBS + " WHERE (i.status='queued' AND coalesce(r.next_retry_at,0)<=?) OR "
                           "(i.status='running' AND i.updated_at<=?) ORDER BY i.updated_at,i.id LIMIT 1",
                           (now, now - LEASE_SECONDS)).fetchone()
        if row is None:
            return None
        lease = uuid.uuid4().hex
        attempts = min(MAX_ATTEMPTS, row["attempts"] + 1)
        conn.execute("INSERT INTO import_runs(job_id,attempts) VALUES (?,?) ON CONFLICT(job_id) DO UPDATE "
                     "SET attempts=excluded.attempts,next_retry_at=0", (row["id"], attempts))
        conn.execute("UPDATE imports SET status='running',progress=25,lease=?,updated_at=? WHERE id=?",
                     (lease, now, row["id"]))
        return row, lease, attempts


class _LostLease(Exception):
    pass


@contextmanager
def _write_guard(job, lease):
    # Only guard the final SQL write. Slow embedding and Redis calls hold no queue lock.
    # A reclaimed worker cannot write, even if its embedding response arrives late.
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM imports WHERE id=? AND lease=? AND status='running'",
                            (job, lease)).fetchone():
            raise _LostLease
        yield
        conn.execute("UPDATE imports SET updated_at=? WHERE id=?", (int(time.time()), job))


def _committed_source(row, document_id):
    # The worker may have stopped between the document commit and queue acknowledgement.
    source = rag_v2.digest(row["tenant"], document_id)[:24]
    try:
        doc = rag_v2.get_store(offline_only=True).read_source(row["tenant"], source)
    except ValueError as exc:
        if exc.args != ("source_not_found",):
            raise
        return None
    return source if (doc["title"], doc["content"]) == (row["title"], row["content"]) else None


def acknowledge_before_delete(tenant, document):
    """Close an unfinished import while the authorized catalog row still proves it committed."""
    if document.origin != "upload" or not document.document_id.startswith("import:"):
        return
    job = document.document_id.removeprefix("import:")
    # Commit the acknowledgement BEFORE deleting from the separate catalog DB.
    # This update serializes with _write_guard and retry. A late worker loses its
    # lease, even if the process stops just after the catalog deletion commits.
    # If deletion fails instead, the original import really did succeed.
    with database() as conn:
        changed = conn.execute("""
            UPDATE imports SET status='succeeded',progress=100,source_id=?,updated_at=?,lease=NULL
            WHERE id=? AND tenant=? AND status IN ('running','queued','failed')
              AND title=? AND (content=? OR content='')
        """, (document.source_id, int(time.time()), job, tenant, document.title, document.body))
        if changed.rowcount:
            conn.execute("UPDATE import_runs SET next_retry_at=0,error_code=NULL WHERE job_id=?", (job,))


def _finish(job, lease, attempts, source, code):
    now = int(time.time())
    retry = code == "INDEX_FAILED" and attempts < MAX_ATTEMPTS
    next_retry = now + RETRY_SECONDS * 2 ** (attempts - 1) if retry else 0
    state = "succeeded" if source else ("queued" if retry else "failed")
    with database() as conn:
        changed = conn.execute("UPDATE imports SET status=?,progress=?,source_id=?,updated_at=?,lease=NULL "
                               "WHERE id=? AND lease=? AND status='running'",
                               (state, 100 if source else 25, source, now, job, lease))
        if changed.rowcount:
            conn.execute("UPDATE import_runs SET next_retry_at=?,error_code=coalesce(?,error_code) WHERE job_id=?",
                         (next_retry, code, job))


def _work_one():
    claim = _claim()
    if claim is None:
        return False
    row, lease, attempts = claim
    document_id = "import:" + row["id"]
    source = code = None
    try:
        if row["status"] == "running":
            source = _committed_source(row, document_id)
        if source is None:
            if row["attempts"] >= MAX_ATTEMPTS:
                code = "LEASE_EXPIRED"
            else:
                source = index_text(row["tenant"], document_id, row["title"], row["content"], "upload",
                                    partial(_write_guard, row["id"], lease))
    except _LostLease:
        return True
    except Exception as exc:
        # Do not retain credentials, URLs or document excerpts from provider errors.
        code = "INDEX_FAILED"
        # An acknowledgement can fail after the document transaction has committed.
        # Reconcile using the same job-specific document ID, even on the last attempt.
        try:
            source = _committed_source(row, document_id)
        except Exception:
            source = None
        if source:
            code = None
        elif isinstance(exc, ValueError):
            if exc.args == ("tenant_chunk_limit_exceeded",):
                code = "TENANT_CHUNK_LIMIT_EXCEEDED"
            elif exc.args in (("invalid_document",), ("document_limit",)):
                code = "INVALID_DOCUMENT"
    _finish(row["id"], lease, attempts, source, code)
    return True


def drain():
    if not _worker.acquire(blocking=False):
        return
    try:
        for _ in range(12):
            if not _work_one():
                break
    finally:
        _worker.release()


def _run_safely(action):
    try:
        action()
    except Exception:
        # A transient dependency failure must not stop polling or undo an accepted submission.
        logging.getLogger(__name__).warning("Import worker step failed: %s", getattr(action, "__name__", "unknown"))


def _purge_finished():
    # An upgrade can expose old terminal rows to the periodic cleaner for the first
    # time. Use a fixed deadline so a restart cannot extend their grace period.
    now = int(time.time())
    legacy_until = int(os.getenv("WORKBENCH_LEGACY_IMPORT_PURGE_AFTER", "0"))
    with database() as conn:
        conn.execute("""DELETE FROM imports WHERE status IN ('succeeded','failed') AND updated_at<?
                        AND (? >= ? OR EXISTS (SELECT 1 FROM import_runs WHERE job_id=imports.id))""",
                     (now - RETENTION_SECONDS, now, legacy_until))


@asynccontextmanager
async def worker_lifespan(_app):
    stop = asyncio.Event()
    async def poll():
        next_cleanup = 0.0
        while not stop.is_set():
            if time.monotonic() >= next_cleanup:
                await asyncio.to_thread(_run_safely, purge_expired_memories)
                await asyncio.to_thread(_run_safely, _purge_finished)
                next_cleanup = time.monotonic() + 60
            await asyncio.to_thread(_run_safely, rag_v2.retry_invalidations)
            await asyncio.to_thread(_run_safely, drain)
            try:
                await asyncio.wait_for(stop.wait(), 3)
            except TimeoutError:
                pass
    task = asyncio.create_task(poll())
    try:
        yield
    finally:
        stop.set()
        await task


def _check_capacity(conn, tenant):
    active = conn.execute("SELECT count(*) FROM imports WHERE tenant=? AND status IN ('queued','running')",
                          (tenant,)).fetchone()[0]
    if active >= 12:
        raise HTTPException(429, "当前租户导入队列已满，请稍后再试。")


@router.post("", status_code=202)
def submit(body: ImportDocument, request: Request, background: BackgroundTasks,
           idempotency_key: Annotated[str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")] = None):
    user, now = principal(request), int(time.time())
    payload = rag_v2.digest(body.title, body.content)
    key = rag_v2.digest(user.tenant, user.username, "explicit" if idempotency_key else "auto", idempotency_key or payload)
    job = rag_v2.digest(key, payload)[:32]
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(_JOBS + " WHERE i.tenant=? AND i.owner=? AND r.request_key=?",
                                (user.tenant, user.username, key)).fetchone()
        if existing:
            if payload != existing["payload_hash"]:
                raise HTTPException(409, "同一幂等键已用于不同的文档。")
            if idempotency_key or existing["status"] != "succeeded":
                return _view(existing)
            # A member can remove a document in the catalog while its seven-day
            # import history still exists. A new paste must not claim a phantom success.
            try:
                rag_v2.get_store(offline_only=True).read_source(user.tenant, existing["source_id"])
            except ValueError as exc:
                if exc.args != ("source_not_found",):
                    raise
            else:
                return _view(existing)
            conn.execute("UPDATE import_runs SET request_key=NULL WHERE job_id=?", (existing["id"],))
            job = uuid.uuid4().hex
        _check_capacity(conn, user.tenant)
        conn.execute("INSERT INTO imports VALUES (?,?,?,?,?,'queued',0,NULL,?,NULL)",
                     (job, user.tenant, user.username, body.title, body.content, now))
        conn.execute("INSERT INTO import_runs(job_id,request_key,payload_hash) VALUES (?,?,?)", (job, key, payload))
        view = _view(_owned(conn, user, job))
    background.add_task(_run_safely, drain)
    return view


@router.post("/{job}/retry", status_code=202)
def retry(job: str, request: Request, background: BackgroundTasks):
    user = principal(request)
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _view(_owned(conn, user, job))["retryable"]:
            raise HTTPException(409, "仅可重试仍有正文的失败任务。")
        _check_capacity(conn, user.tenant)
        conn.execute("UPDATE imports SET status='queued',progress=0,lease=NULL,updated_at=? WHERE id=?",
                     (int(time.time()), job))
        conn.execute("UPDATE import_runs SET attempts=0,next_retry_at=0 WHERE job_id=?", (job,))
        view = _view(_owned(conn, user, job))
    background.add_task(_run_safely, drain)
    return view


@router.get("")
def history(request: Request, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    user = principal(request)
    # Only a boolean is needed for retryability. Do not load a page of full documents.
    with database() as conn:
        rows = conn.execute("""
            SELECT i.id,i.title,i.updated_at,i.status,i.progress,i.source_id,length(i.content)>0 AS content,
                   coalesce(r.attempts,0) AS attempts,r.error_code,r.next_retry_at
            FROM imports i LEFT JOIN import_runs r ON r.job_id=i.id
            WHERE i.tenant=? AND i.owner=?
            ORDER BY i.status IN ('queued','running') DESC,i.updated_at DESC,i.id
            LIMIT ? OFFSET ?
        """, (user.tenant, user.username, limit + 1, offset)).fetchall()
    return {"items": [_view(row) for row in rows[:limit]], "has_more": len(rows) > limit,
            "retention_days": RETENTION_SECONDS // 86400}


@router.get("/{job}")
def status(job: str, request: Request):
    with database() as conn:
        return _view(_owned(conn, principal(request), job))
