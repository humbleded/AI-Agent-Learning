"""Durable import queue with a bounded worker and tenant-scoped Redis job snapshots."""
import asyncio
from contextlib import asynccontextmanager
import json
import threading
import time
import uuid

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from platform_auth import principal
from platform_cache import BackendUnavailable, backend, cache_key
from platform_storage import database, purge_expired_memories

router = APIRouter(prefix="/api/imports")
_worker = threading.Lock()
LEASE_SECONDS = 300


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


def index_text(tenant, document_id, title, content, origin):
    from rag_v2 import get_store
    return get_store().put_text(tenant, document_id, title, content, origin=origin)


def _view(row):
    return {key: row[key] for key in ("id", "status", "progress", "source_id")}


def _status_key(row):
    return cache_key("import", row["tenant"], row["owner"], row["id"])


def _work_one():
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        row = conn.execute("SELECT * FROM imports WHERE status='queued' OR "
                           "(status='running' AND updated_at<=?) ORDER BY updated_at,id LIMIT 1",
                           (now-LEASE_SECONDS,)).fetchone()
        if row is None:
            return False
        lease = uuid.uuid4().hex
        conn.execute("UPDATE imports SET status='running',progress=25,lease=?,updated_at=? WHERE id=?",
                     (lease, now, row["id"]))
    try:
        source = index_text(row["tenant"], "import:"+row["id"], row["title"], row["content"], "upload")
        state, progress = "succeeded", 100
    except Exception:
        # Provider exceptions can contain credentials, request URLs or document excerpts.
        source, state, progress = None, "failed", 25
    with database() as conn:
        changed = conn.execute("UPDATE imports SET status=?,progress=?,source_id=?,content='',updated_at=?,lease=NULL "
                               "WHERE id=? AND lease=?", (state, progress, source, int(time.time()), row["id"], lease))
    if changed.rowcount:
        view = {"id": row["id"], "status": state, "progress": progress, "source_id": source}
        try:
            backend().set(_status_key(row), json.dumps(view), 3600)
        except BackendUnavailable:
            pass  # The durable terminal record is available after Redis recovers.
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


@asynccontextmanager
async def worker_lifespan(_app):
    stop = asyncio.Event()
    async def poll():
        next_cleanup = 0.0
        while not stop.is_set():
            if time.monotonic() >= next_cleanup:
                await asyncio.to_thread(purge_expired_memories)
                next_cleanup = time.monotonic() + 60
            await asyncio.to_thread(drain)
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


@router.post("", status_code=202)
def submit(body: ImportDocument, request: Request, background: BackgroundTasks):
    user, job, now = principal(request), uuid.uuid4().hex, int(time.time())
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM imports WHERE status IN ('succeeded','failed') AND updated_at<?", (now-7*86400,))
        active = conn.execute("SELECT count(*) FROM imports WHERE tenant=? AND status IN ('queued','running')",
                              (user.tenant,)).fetchone()[0]
        if active >= 12:
            raise HTTPException(429, "当前租户导入队列已满，请稍后再试。")
        conn.execute("INSERT INTO imports VALUES (?,?,?,?,?,'queued',0,NULL,?,NULL)",
                     (job, user.tenant, user.username, body.title, body.content, now))
    background.add_task(drain)
    return {"id": job, "status": "queued", "progress": 0, "source_id": None}


@router.get("/{job}")
def status(job: str, request: Request):
    user = principal(request)
    cached = backend().get(cache_key("import", user.tenant, user.username, job))
    if cached is not None:
        return json.loads(cached)
    with database() as conn:
        row = conn.execute("SELECT * FROM imports WHERE id=? AND tenant=? AND owner=?",
                           (job, user.tenant, user.username)).fetchone()
    if row is None:
        raise HTTPException(404, "未找到导入任务。")
    return _view(row)
