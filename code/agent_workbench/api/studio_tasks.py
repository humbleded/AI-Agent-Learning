"""Account-scoped studio history. Producers own state transitions independently of SSE readers."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
import inspect
import json
import logging
from queue import Empty, SimpleQueue
import sqlite3
import threading
import time
from typing import Annotated, Literal
import uuid

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from platform_auth import principal
from platform_storage import database
import rag_v2 as rag
import telemetry

router = APIRouter(prefix="/api/studio/tasks")
HISTORY_LIMIT = 100
RUN_SECONDS = 300
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="studio")
_slots = threading.BoundedSemaphore(4)
SUMMARY = "id, title, status, created_at, updated_at"
Count = Annotated[int, Field(ge=0, le=2**31 - 1)]


class StudioFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(StudioFields):
    citation_id: str = Field(pattern=r"^K[1-9][0-9]?$")
    source_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=1024)
    relative_path: str = Field(min_length=1, max_length=4096)
    excerpt: str = Field(max_length=8192)


class Step(StudioFields):
    node: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=1024)
    query: str | None = Field(default=None, max_length=1000)


class IndexStats(StudioFields):
    sync_status: Literal["never", "running", "failed", "complete", "partial", "unavailable", "limit_exceeded"] | None = None
    last_success_at: int | None = Field(default=None, ge=0)
    index_failed_count: Count | None = None
    scan_status: Literal["complete", "partial", "unavailable", "limit_exceeded"] | None = None
    capacity_error: Literal["TENANT_CHUNK_LIMIT_EXCEEDED"] | None = None
    candidate_count: Count
    read_count: Count
    read_failed_count: Count
    empty_count: Count
    indexed_file_count: Count
    chunk_count: Count
    skipped_count: Count


class CitationCheck(StudioFields):
    claim_count: Count
    unsupported_count: Count
    coverage: float | None = Field(ge=0, le=1)
    warnings: list[Annotated[str, Field(max_length=160)]] = Field(max_length=8)
    offsets: dict[Annotated[str, Field(pattern=r"^K[1-8]$")], Count] = Field(max_length=8)


class UsedMemory(StudioFields):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    kind: Literal["preference", "semantic", "episodic", "procedural"]
    reason: str = Field(min_length=1, max_length=100)


class Result(StudioFields):
    used_memories: list[UsedMemory] | None = Field(default=None, max_length=8)
    answer: str = Field(min_length=1, max_length=16000)
    sources: list[Source] = Field(max_length=8)
    refused: bool
    search_count: Count
    reason_code: Literal["NO_READABLE_DOCUMENTS", "INSUFFICIENT_EVIDENCE", "INVALID_CITATIONS"] | None = None
    next_step: str | None = Field(default=None, max_length=2048)
    answer_provider: str | None = Field(default=None, max_length=128)
    mode: Literal["hybrid", "bm25"] | None = None
    tokens: Count | None = None
    model_calls: Count | None = None
    citation_check: CitationCheck | None = None
    rerank_degraded: bool = False
    rerank_reason: str | None = Field(default=None, max_length=64)


class TaskSnapshot(StudioFields):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    status: Literal["running", "completed", "error"]
    result: Result | None = None
    sources: list[Source] = Field(default_factory=list, max_length=8)
    steps: list[Step] = Field(default_factory=list, max_length=32)
    index_stats: IndexStats | None = None
    error: str | None = Field(default=None, max_length=2048)
    error_next_step: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def terminal_event(self):
        if self.status == "completed" and self.result is None:
            raise ValueError("completed task requires its final result")
        if self.status == "error" and not (self.error or "").strip():
            raise ValueError("failed task requires its error message")
        return self

    def columns(self):
        data = self.model_dump(exclude_unset=True)
        columns = {"title": self.title, "question": self.question, "status": self.status,
                   "error": self.error, "error_next_step": self.error_next_step}
        for field in ("result", "sources", "steps", "index_stats"):
            value = data.get(field, [] if field in ("sources", "steps") else None)
            columns[field + "_json"] = json.dumps(value, ensure_ascii=False, separators=(",", ":")) if value is not None else None
        return columns


def _owner(request):
    user = principal(request)
    app = getattr(request, "scope", {}).get("app")
    get_core = getattr(getattr(app, "state", None), "knowledge_core", None)
    return {"tenant": user.tenant, "owner": user.username, "_core": get_core}


def _catalog(keys, identifiers):
    tenant = keys["tenant"]
    store = rag.get_store(offline_only=True)
    core = keys.get("_core")
    allowed = core().visible_vault_ids(store, tenant, identifiers=identifiers) if core else ()
    return store, allowed


def _cards(task):
    return [*task.get("sources", []), *(task.get("result") or {}).get("sources", [])]


def _resolve_versions(keys, task):
    """Legacy/browser cards carry no trusted version. Match all displayed fields on the server."""
    cards = _cards(task)
    if not cards:
        return {}
    identifiers = {card["source_id"] for card in cards}
    store, allowed = _catalog(keys, identifiers)
    visible, _ = rag._visible(keys["tenant"], allowed)
    docs, chunks = rag.cards, rag.chunks
    stmt = (sa.select(docs.c.source_id, docs.c.title, docs.c.relative_path, chunks.c.body, chunks.c.chunk_id)
            .select_from(chunks.join(docs)).where(visible, docs.c.source_id.in_(identifiers),
                                                  chunks.c.body.in_({card["excerpt"] for card in cards})))
    with store.engine.connect() as conn:
        matches = {tuple(row[:4]): row.chunk_id for row in conn.execute(stmt)}
    versions = {}
    for card in cards:
        fields = tuple(card[key] for key in ("source_id", "title", "relative_path", "excerpt"))
        cid = card["citation_id"]
        pair = (card["source_id"], matches.get(fields, ""))
        versions[cid] = pair if versions.get(cid, pair) == pair else ("", "")
    return versions


def _live(keys, versions):
    if not versions:
        return {}
    try:
        pairs = {tuple(pair) for pair in versions.values()}
        store, allowed = _catalog(keys, {source for source, _ in pairs})
        current = store._current_chunks(keys["tenant"], pairs, allowed)
        return {cid: pair[0] for cid, pair in versions.items() if tuple(pair) in current}
    except Exception:
        # Unavailable dependencies must never fall back to an unchecked historical answer.
        return {}


def _safe_data(keys, versions, data):
    """Filter the whole answer and any follow-up queries derived from earlier tool results."""
    return _filter_data(versions, data, _live(keys, versions))


def _filter_data(versions, data, live):
    def retained(cards):
        return [card for card in cards if live.get(card["citation_id"]) == card["source_id"]]

    cards = _cards(data)
    if len(live) == len(versions) and len(retained(cards)) == len(cards):
        return data
    safe = {**data, "sources": retained(data.get("sources", []))}
    if "query" in safe:
        safe["query"] = ""
    if "steps" in safe:
        safe["steps"] = [{k: v for k, v in step.items() if k != "query"} for step in safe["steps"]]
    result = safe if "answer" in safe else safe.get("result")
    if result:
        notice = "资料已变化或当前无法核对，请重新查询。"
        offsets = (result.get("citation_check") or {}).get("offsets", {})
        refusal = {**result, "sources": retained(result["sources"]), "refused": True,
                   "answer": notice, "reason_code": "INVALID_CITATIONS", "next_step": notice,
                   "citation_check": {"claim_count": 0, "unsupported_count": 0, "coverage": None,
                                      "warnings": [notice], "offsets": {k: v for k, v in offsets.items() if k in live}}}
        if result is safe:
            return refusal
        safe["result"] = refusal
    return safe


def _record_versions(conn, keys, versions):
    conn.execute("""INSERT INTO studio_evidence(task_id,versions_json) VALUES (?,?)
                    ON CONFLICT(task_id) DO UPDATE SET versions_json=excluded.versions_json""",
                 (keys["id"], json.dumps(versions)))


def _history(conn, keys):
    task = _detail(conn, keys)
    row = conn.execute("SELECT versions_json FROM studio_evidence WHERE task_id=:id", keys).fetchone()
    return task, json.loads(row[0]) if row else None


def _view(keys, task, versions):
    # Resolve old records on read only, after the SQLite transaction has closed.
    if versions is None:
        versions = _resolve_versions(keys, task)
    return _safe_data(keys, versions, task)


def _detail(conn, keys):
    row = conn.execute(f"SELECT {SUMMARY}, question, result_json, sources_json, steps_json, index_stats_json,"
                       " error, error_next_step FROM studio_tasks WHERE tenant=:tenant AND owner=:owner AND id=:id",
                       keys).fetchone()
    if row is None:
        raise HTTPException(404, "未找到这条工作室任务。")
    task = dict(row)
    run = conn.execute("SELECT trace_id FROM studio_runs WHERE task_id=:id", keys).fetchone()
    if run:
        task["trace_id"] = run[0]
    for field in ("result", "sources", "steps", "index_stats"):
        value = task.pop(field + "_json")
        task[field] = json.loads(value) if value is not None else None
    return task


def _write_time(conn, owner):
    # Under the writer lock, even simultaneous requests receive distinct, sortable milliseconds.
    latest = conn.execute("SELECT MAX(updated_at) FROM studio_tasks WHERE tenant=:tenant AND owner=:owner",
                          owner).fetchone()[0]
    return max(time.time_ns() // 1_000_000, (latest or 0) + 1)


@router.get("")
def list_tasks(request: Request):
    with database() as conn:
        _expire(conn)
        rows = conn.execute(f"SELECT {SUMMARY} FROM studio_tasks WHERE tenant=:tenant AND owner=:owner"
                            " ORDER BY updated_at DESC LIMIT :limit", {**_owner(request), "limit": HISTORY_LIMIT})
        return {"items": [dict(row) for row in rows], "server_stream": True}


@router.get("/{task_id}")
def read_task(task_id: str, request: Request):
    keys = {**_owner(request), "id": task_id}
    with database() as conn:
        _expire(conn)
        task, versions = _history(conn, keys)
    return _view(keys, task, versions)


@router.post("", status_code=201)
def create_task(body: TaskSnapshot, request: Request):
    return _create(body, _owner(request))


def _create(body, owner, trace_id=None):
    snapshot = body.model_dump(exclude_unset=True)
    versions = _resolve_versions(owner, snapshot)
    body = TaskSnapshot.model_validate(_safe_data(owner, versions, snapshot))
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn)
        keys = {**owner, "id": uuid.uuid4().hex, "now": _write_time(conn, owner)}
        conn.execute("""
            INSERT INTO studio_tasks(id, tenant, owner, title, question, status, result_json, sources_json,
                                     steps_json, index_stats_json, error, error_next_step, created_at, updated_at)
            VALUES (:id,:tenant,:owner,:title,:question,:status,:result_json,:sources_json,
                    :steps_json,:index_stats_json,:error,:error_next_step,:now,:now)""", {**keys, **body.columns()})
        if trace_id:
            conn.execute("INSERT INTO studio_runs(task_id,trace_id,deadline) VALUES (?,?,?)",
                         (keys["id"], trace_id, int(time.time()) + RUN_SECONDS))
        _record_versions(conn, keys, versions)
        # Never evict an active producer. Free a slot from the oldest finished or legacy records.
        conn.execute("""
            DELETE FROM studio_tasks WHERE id IN (
                SELECT id FROM studio_tasks WHERE tenant=:tenant AND owner=:owner
                ORDER BY (status='running' AND id IN (SELECT task_id FROM studio_runs)) DESC,
                         updated_at DESC LIMIT -1 OFFSET :limit)""", {**owner, "limit": HISTORY_LIMIT})
        task = _detail(conn, keys)
    return _view(keys, task, versions)


@router.put("/{task_id}")
def update_task(task_id: str, body: TaskSnapshot, request: Request):
    owner = _owner(request)
    snapshot = body.model_dump(exclude_unset=True)
    versions = _resolve_versions(owner, snapshot)
    body = TaskSnapshot.model_validate(_safe_data(owner, versions, snapshot))
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        keys = {**owner, "id": task_id, "now": _write_time(conn, owner)}
        if _detail(conn, keys).get("trace_id"):
            raise HTTPException(409, "服务端执行的任务不能由浏览器改写。")
        _update(conn, keys, body)
        _record_versions(conn, keys, versions)
        task = _detail(conn, keys)
    return _view(keys, task, versions)


@router.delete("/{task_id}", status_code=204)
def delete_task(task_id: str, request: Request):
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn)
        task = _detail(conn, {**_owner(request), "id": task_id})
        if task.get("trace_id") and task["status"] == "running":
            raise HTTPException(409, "请先停止任务。")
        deleted = conn.execute("DELETE FROM studio_tasks WHERE tenant=:tenant AND owner=:owner AND id=:id",
                               {**_owner(request), "id": task_id})
        if not deleted.rowcount:
            raise HTTPException(404, "未找到这条工作室任务。")
    return Response(status_code=204)


def _update(conn, keys, body):
    conn.execute("""
        UPDATE studio_tasks SET title=:title, question=:question, status=:status, result_json=:result_json,
            sources_json=:sources_json, steps_json=:steps_json, index_stats_json=:index_stats_json,
            error=:error, error_next_step=:error_next_step, updated_at=:now
        WHERE tenant=:tenant AND owner=:owner AND id=:id""", {**keys, **body.columns()})


def _expire(conn):
    # Also close old clients' abandoned snapshots after a longer grace period.
    now = int(time.time())
    conn.execute("""
        UPDATE studio_tasks SET status='error', error='执行超时或服务中断。',
            error_next_step='请重新执行。', updated_at=MAX(updated_at+1, ?)
        WHERE status='running' AND (id IN (SELECT task_id FROM studio_runs WHERE deadline <= ?)
            OR (updated_at < ? AND id NOT IN (SELECT task_id FROM studio_runs)))""",
                 (now * 1000, now, (now - 900) * 1000))


@asynccontextmanager
async def recovery_lifespan():
    async def sweep():
        while True:
            try:
                await asyncio.to_thread(recover)
            except (sqlite3.Error, OSError):
                logging.getLogger("workbench").warning("studio recovery unavailable")
            await asyncio.sleep(30)

    def recover():
        with database() as conn:
            _expire(conn)

    task = asyncio.create_task(sweep())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@router.post("/{task_id}/cancel")
def cancel(task_id: str, request: Request):
    keys = {**_owner(request), "id": task_id}
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn)
        task = _detail(conn, keys)
        if not task.get("trace_id") or task["status"] != "running":
            raise HTTPException(409, "只能停止正在运行的服务端任务。")
        conn.execute("""UPDATE studio_tasks SET status='cancelled', updated_at=:now
                        WHERE tenant=:tenant AND owner=:owner AND id=:id""",
                     {**keys, "now": _write_time(conn, keys)})
        telemetry.trace_outcome("cancelled", task_id=task_id)
        task, versions = _history(conn, keys)
    return _view(keys, task, versions)


def _apply(snapshot, event, data):
    if event == "step":
        snapshot["steps"].append(data)
    elif event == "index":
        snapshot["index_stats"] = data
        snapshot["steps"].append({"node": "index", "label":
            f"本次可检索 {data['indexed_file_count']} 份已入库资料、{data['chunk_count']} 个片段。"})
    elif event == "retrieval":
        cards = {s["citation_id"]: s for s in snapshot["sources"]}
        cards.update({s["citation_id"]: s for s in data["sources"]})
        snapshot["sources"] = list(cards.values())
        snapshot["steps"].append({"node": "search", "query": data["query"], "label":
            f"第 {data['search_count']} 次检索 · 找到 {len(data['sources'])} 个片段"})
    elif event == "final":
        snapshot.update(status="completed", sources=data["sources"], result=data)
    elif event == "error":
        snapshot.update(status="error", error=data["message"], error_next_step=data.get("next_step"))


def _persist(keys, body):
    versions = keys.get("_versions", {})
    body = TaskSnapshot.model_validate(_safe_data(keys, versions, body.model_dump(exclude_unset=True)))
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire(conn)
        row = conn.execute("""SELECT status FROM studio_tasks WHERE tenant=:tenant AND owner=:owner AND id=:id""",
                           keys).fetchone()
        if not row or row[0] != "running":
            return row[0] if row else "cancelled"
        _update(conn, {**keys, "now": _write_time(conn, keys)}, body)
        _record_versions(conn, keys, versions)
    return "saved"


def _produce(user, keys, body, parts, queue):
    versions = {}
    try:
        for part in parts:
            event, data = part["event"], part["data"]
            versions.update(getattr(part, "versions", {}))
            # Build a fresh snapshot so a malformed event cannot poison the last good state.
            snapshot = body.model_dump(exclude_unset=True)
            _apply(snapshot, event, data)
            updated = TaskSnapshot.model_validate(snapshot)
            state = _persist({**keys, "_versions": versions}, updated)
            if state == "cancelled":
                telemetry.trace_outcome("cancelled")
                queue.put(("cancelled", {}))
                return
            if state != "saved":
                raise RuntimeError("execution_expired")
            body = updated
            telemetry.knowledge_event(event, data)
            queue.put((event, data, versions.copy()))
            if event in ("final", "error"):
                return
        raise RuntimeError("incomplete_stream")
    except Exception:
        failure = {"code": "STUDIO_FAILED", "message": "任务执行中断。", "next_step": "请刷新任务列表后重试。"}
        try:
            failed = body.model_copy(update={"status": "error", "error": failure["message"],
                                             "error_next_step": failure["next_step"]})
            state = _persist({**keys, "_versions": versions}, failed)
            if state == "cancelled":
                telemetry.trace_outcome("cancelled")
                queue.put(("cancelled", {}))
                return
        except (sqlite3.Error, OSError):
            logging.getLogger("workbench").warning("studio terminal persistence unavailable")
        telemetry.knowledge_event("error", failure)
        queue.put(("error", failure))
    finally:
        try:
            parts.close()
            telemetry.finish_studio(user)
        finally:
            _slots.release()
            queue.put(None)


class _EvidenceFrame:
    """One bounded handoff from a DB worker to the outermost ASGI send."""

    def __init__(self, keys, versions, event, data):
        self.keys, self.versions, self.event, self.data = keys, versions, event, data
        self.gate = threading.Lock()
        self.release = threading.Event()
        self.replacement = None
        self.deadline = 0.0
        self.claimed = False
        self.transport = None

    def _filtered(self, live):
        data = _filter_data(self.versions, self.data, live)
        if data is self.data:
            return None  # Already encoded, unchanged.
        return f"event: {self.event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()

    def _prepare(self, loop, ready):
        try:
            if self.release.is_set():
                return
            tenant = self.keys["tenant"]
            pairs = set(self.versions.values())
            # Read the filesystem scope before locking; do not borrow another
            # connection or call an external encoder while holding the transaction.
            store, allowed = _catalog(self.keys, {source for source, _ in pairs})
            if self.release.is_set():
                return
            with rag.tenant_delivery(store.engine, tenant) as conn:
                if self.release.is_set():
                    return
                if allowed:
                    manifest = conn.scalar(sa.select(rag.sync_state.c.manifest).where(rag.sync_state.c.tenant == tenant))
                    if manifest is not None:
                        allowed = allowed.intersection(manifest)
                current = store._current_chunks(tenant, pairs, allowed, connection=conn)
                live = {cid: pair[0] for cid, pair in self.versions.items() if pair in current}
                self.replacement = self._filtered(live)
                with self.gate:
                    self.deadline = time.monotonic() + 0.2
                try:
                    loop.call_soon_threadsafe(ready.set)
                    self.release.wait(0.2)
                finally:
                    with self.gate:
                        self.deadline = 0.0
                    # Expiry can invalidate an unclaimed offer, but must never let a
                    # writer overtake a frame between a successful claim and send.
                    # A blocking send may itself be waiting for a writer. Only use
                    # that escape once the transport has actually started running.
                    while self.claimed and not self.release.wait(0.01):
                        pending = self.transport
                        if pending is not None and (not inspect.iscoroutine(pending)
                                or inspect.getcoroutinestate(pending) != inspect.CORO_CREATED):
                            break
        except Exception:
            logging.getLogger("workbench").warning("Studio delivery verification unavailable")
        finally:
            if not self.release.is_set() and not loop.is_closed():
                loop.call_soon_threadsafe(ready.set)

    def _claim(self):
        # A delayed event loop cannot claim an offer after its DB lock expired.
        if not self.gate.acquire(blocking=False):
            return False
        try:
            self.claimed = time.monotonic() < self.deadline
            return self.claimed
        finally:
            self.gate.release()

    async def dispatch(self, message, send):
        loop, ready = asyncio.get_running_loop(), asyncio.Event()
        loop.run_in_executor(None, self._prepare, loop, ready)
        try:
            try:
                await asyncio.wait_for(ready.wait(), timeout=1.5)
            except TimeoutError:
                pass
            else:
                if self.replacement is not None:
                    message = {**message, "body": self.replacement}
                # This callback only runs once send yields. Check the deadline
                # after scheduling it, immediately before entering the transport.
                loop.call_soon(self.release.set)
                if self._claim():
                    self.transport = send(message)
                    return await self.transport
            self.release.set()
            await send({**message, "body": self._filtered({})})
        finally:
            self.release.set()
            self.transport = None


class DeliveryMiddleware:
    """Prevent HTTP middleware from prefetching the next event while a send is blocked."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].rstrip("/").endswith("/api/studio/tasks/stream"):
            return await self.app(scope, receive, send)
        sent = scope["studio.sent"] = asyncio.Event()

        async def deliver(message):
            frame = scope.pop("studio.frame", None) if message["type"] == "http.response.body" else None
            if frame is None:
                await send(message)
            else:
                await frame.dispatch(message, send)
            if message["type"] in ("http.response.start", "http.response.body"):
                sent.set()

        await self.app(scope, receive, deliver)


def start_stream(request, question, parts, encode):
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "执行队列已满，请稍后重试。")
    queue = SimpleQueue()
    try:
        user, owner = principal(request), _owner(request)
        body = TaskSnapshot(title=question[:80], question=question, status="running", steps=[], sources=[])
        task = _create(body, owner, telemetry.current_id())
        keys = {**owner, "id": task["id"]}
        telemetry.trace_outcome("running", task_id=task["id"])
        try:
            _pool.submit(copy_context().run, _produce, user, keys, body, parts, queue)
        except RuntimeError as exc:
            telemetry.trace_outcome("error")
            _persist(keys, body.model_copy(update={"status": "error", "error": "执行服务暂不可用。"}))
            raise HTTPException(503, "执行服务暂不可用。") from exc
        telemetry.detach_studio(task["id"])
    except Exception:
        _slots.release()
        raise

    scope = getattr(request, "scope", {})

    def take():
        try:
            item = queue.get(timeout=1)
        except Empty:
            return ": keep-alive\n\n"
        if item is None:
            return None
        event, data, *bindings = item
        if event in ("retrieval", "final"):
            data = _safe_data(keys, bindings[0], data)
            if bindings[0] and "studio.sent" in scope:
                scope["studio.frame"] = _EvidenceFrame(keys, bindings[0], event, data)
        return encode(event, data)

    async def events():
        sent = scope.get("studio.sent")
        first = True
        while True:
            if sent is not None:
                await sent.wait()
                sent.clear()
            if first:
                first = False
                yield encode("task", {"id": task["id"], "updated_at": task["updated_at"]})
                continue
            chunk = await asyncio.to_thread(take)
            if chunk is None:
                return
            yield chunk

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "X-Task-Id": task["id"], "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
