"""Authenticated file ingestion, tenant document management and explicit vault sync."""
from hashlib import sha256
from pathlib import PurePosixPath
import re
from threading import BoundedSemaphore
from unicodedata import normalize

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse
from python_multipart.exceptions import MultipartParseError
import sqlalchemy as sa
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from platform_auth import principal
from platform_jobs import acknowledge_before_delete
import rag_sources
import rag_v2 as rag

MAX_FILES = 8
MAX_FILE_BYTES = 4 * 1024**2
MAX_BATCH_BYTES = 8 * 1024**2
MAX_TEXT_BYTES = 1024**2
_slots = BoundedSemaphore(2)
_formats = {
    "md": {"text/markdown", "text/x-markdown", "text/plain"},
    "txt": {"text/plain"},
    "pdf": {"application/pdf"},
}
_errors = {
    "INVALID_NAME": "文件名包含路径、特殊字符或超过 120 字。",
    "DUPLICATE_NAME": "同一批内有重名文件，请分别提交。",
    "UNSUPPORTED_TYPE": "只接受 MD、TXT 和 PDF，请核对扩展名与实际内容。",
    "EMPTY_CONTENT": "未提取到正文。扫描版 PDF 请先转成可复制的文字。",
    "PARSE_FAILED": "无法解析文件，请检查 PDF 是否损坏、加密，或文本是否为 UTF-8。",
    "FILE_LIMIT": "单个文件上限 4 MiB，正文上限 1 MiB，PDF 最多 200 页。",
    "TENANT_CHUNK_LIMIT_EXCEEDED": "租户片段已达上限，请释放空间后重试。",
    "DOCUMENT_CHANGED": "文档已被其他操作更新，请刷新后重试。",
    "INDEX_FAILED": "索引写入失败，请稍后重试。",
}


class FileRejected(ValueError):
    pass


def _extract(file, kind):
    mime = (file.content_type or "").split(";")[0].strip().lower()
    if kind not in _formats or mime not in _formats[kind] | {"", "application/octet-stream"}:
        raise FileRejected("UNSUPPORTED_TYPE")
    raw = file.file.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise FileRejected("FILE_LIMIT")
    if not raw.strip():
        raise FileRejected("EMPTY_CONTENT")
    if raw.startswith(b"%PDF-") != (kind == "pdf"):
        raise FileRejected("UNSUPPORTED_TYPE")
    try:
        body = ("\n\n".join(rag_sources.pdf_pages(raw, max_bytes=MAX_TEXT_BYTES))
                if kind == "pdf" else raw.decode("utf-8-sig"))
    except rag_sources.PdfLimit:
        raise FileRejected("FILE_LIMIT") from None
    except Exception:
        raise FileRejected("PARSE_FAILED") from None
    if not body.strip():
        raise FileRejected("EMPTY_CONTENT")
    if len(body.encode()) > MAX_TEXT_BYTES:
        raise FileRejected("FILE_LIMIT")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", body):
        raise FileRejected("UNSUPPORTED_TYPE")
    return body, {"content_hash": sha256(raw).hexdigest(), "file_bytes": len(raw),
                  "file_type": kind, "processing_version": "upload-text-v1"}


def _save_files(tenant, files, versions=()):
    store = rag.get_store()
    previous = store.catalog(tenant, "file")
    items, errors, seen = [], [], set()
    for file, version in zip(files, versions or [None] * len(files), strict=True):
        name = normalize("NFC", file.filename or "")
        old = None
        try:
            if (not 1 <= len(name) <= 120 or name[0] == "." or name != name.strip()
                    or re.search(r'[/\\:<>"|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', name)):
                name = "（无效文件名）"
                raise FileRejected("INVALID_NAME")
            doc_id = "file:" + rag.digest(name.casefold())
            if doc_id in seen:
                raise FileRejected("DUPLICATE_NAME")
            seen.add(doc_id)
            old = previous.get(doc_id)
            path = PurePosixPath(name)
            body, fields = _extract(file, path.suffix[1:].lower())
            # A fresh catalog read can reject a conflict early, never authorize an overwrite.
            # Legacy uploads can only create a new entry or replay identical input.
            if version and (not old or old["fingerprint"] != version):
                raise rag.DocumentChanged
            if not version and old:
                if old["relative_path"] != name or old["input_fields"].get("content_hash") != fields["content_hash"]:
                    raise rag.DocumentChanged
                # An identical legacy replay must not switch to INSERT if the row disappears.
                version = old["fingerprint"]
            parts = rag.split_text(body)
            source = store.put_parts(tenant, doc_id, path.stem, body, parts, origin="file", relative_path=name,
                                     input_fields=fields, expected_version=version or None,
                                     reject_conflict=True)
            items.append({"file_name": name, "source_id": source, "chunk_count": len(parts)})
            continue
        except FileRejected as exc:
            code = exc.args[0]
        except rag.DocumentChanged:
            code = "DOCUMENT_CHANGED"
        except Exception as exc:
            code = ("TENANT_CHUNK_LIMIT_EXCEEDED" if isinstance(exc, ValueError)
                    and exc.args == ("tenant_chunk_limit_exceeded",) else "INDEX_FAILED")
        errors.append({"file_name": name, "code": code, "message": _errors[code],
                       "previous_retained": old is not None and code != "DOCUMENT_CHANGED"})
    return {"items": items, "file_errors": errors}


async def _upload(request: Request):
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise HTTPException(415, "请使用 multipart 上传文件。")
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "上传通道繁忙，请稍后重试。")
    try:
        async def bounded_body():
            size = 0
            async for block in request.stream():
                size += len(block)
                if size > MAX_BATCH_BYTES + 65536:
                    raise MultiPartException("body too large")
                yield block

        try:
            form = await MultiPartParser(request.headers, bounded_body(), max_files=MAX_FILES,
                                         max_fields=MAX_FILES, max_part_size=64).parse()
        except MultiPartException as exc:
            if exc.message == "body too large":
                raise HTTPException(413, "每批文件总大小不能超过 8 MiB。") from None
            raise HTTPException(422, "每批请上传 1–8 份文件。") from None
        except MultipartParseError:
            raise HTTPException(422, "上传数据格式错误。") from None
        try:
            files = form.getlist("files")
            versions = form.getlist("versions")
            if not files or set(form) - {"files", "versions"} or any(not isinstance(f, UploadFile) for f in files):
                raise HTTPException(422, "请使用 files 字段上传文件。")
            if versions and (len(versions) != len(files) or any(
                    not isinstance(v, str) or v and not re.fullmatch(r"[0-9a-f]{64}", v) for v in versions)):
                raise HTTPException(422, "versions 须按 files 顺序逐个提交目录版本，新文件留空。")
            if sum(f.size for f in files) > MAX_BATCH_BYTES:
                raise HTTPException(413, "每批文件总大小不能超过 8 MiB。")
            try:
                result = await run_in_threadpool(_save_files, principal(request).tenant, files, versions)
            except Exception:
                raise HTTPException(503, "文档目录暂不可用，请稍后重试。") from None
            if not result["items"] and all(e["code"] == "DOCUMENT_CHANGED" for e in result["file_errors"]):
                return JSONResponse({**result, "detail": _errors["DOCUMENT_CHANGED"]}, status_code=409)
            return result
        finally:
            await form.close()
    finally:
        _slots.release()


def _list(store, tenant, vault_ids):
    visible, _ = rag._visible(tenant, vault_ids)
    cards, chunks = rag.cards, rag.chunks
    count = (sa.select(sa.func.count()).select_from(chunks).where(chunks.c.tenant == cards.c.tenant,
             chunks.c.document_id == cards.c.document_id).scalar_subquery())
    size = (sa.func.octet_length(cards.c.body) if store.engine.dialect.name == "postgresql"
            else sa.func.length(sa.cast(cards.c.body, sa.LargeBinary)))
    stmt = sa.select(cards.c.source_id, cards.c.title, cards.c.origin, cards.c.relative_path, cards.c.fingerprint,
                     cards.c.input_fields, count.label("chunk_count"), size.label("size_bytes")).where(
                         visible).order_by(cards.c.origin, cards.c.relative_path, cards.c.source_id)
    items = []
    with store.engine.connect() as conn:
        for row in conn.execute(stmt):
            fields = row.input_fields
            suffix = PurePosixPath(row.relative_path).suffix[1:].lower()
            kind = fields.get("file_type") or (suffix if suffix in _formats else "txt")
            if row.origin == "media":
                kind = "media"
            elif row.origin == "upload":
                kind = "txt"
            items.append({"source_id": row.source_id, "title": row.title, "origin": row.origin,
                          "relative_path": row.relative_path, "file_type": kind,
                          "version": row.fingerprint, "file_bytes": fields.get("file_bytes"),
                          "size_bytes": row.size_bytes, "chunk_count": row.chunk_count,
                          "can_delete": row.origin != "media"})
    return {"items": items, "document_count": len(items), "chunk_limit": rag.MAX_TENANT_CHUNKS,
            "chunk_count": sum(r["chunk_count"] for r in items), "size_bytes": sum(r["size_bytes"] for r in items)}


def _document(store, tenant, source_id, vault_ids, version):
    visible, _ = rag._visible(tenant, vault_ids)
    with store.engine.connect() as conn:
        row = conn.execute(sa.select(rag.cards).where(visible, rag.cards.c.source_id == source_id)).first()
    if not row:
        raise HTTPException(404, "未找到该文档。")
    if version is not None and row.fingerprint != version:
        raise HTTPException(409, _errors["DOCUMENT_CHANGED"])
    return row


def _sync(core, store, tenant, generation):
    try:
        if core.vault_tenant() != tenant:
            raise rag.SyncBusy
        core.persistent_index(tenant, "bm25", {}, sync_generation=generation)
    except Exception:
        # Never persist the provider message, paths, or document text.
        store.finish_sync(tenant, generation, "failed", {})


def router_for(knowledge_core):
    router = APIRouter(prefix="/api")
    router.add_api_route("/rag/documents", _upload, methods=["POST"])

    @router.get("/rag/documents")
    def documents(request: Request):
        tenant = principal(request).tenant
        try:
            store = rag.get_store(offline_only=True)
            return _list(store, tenant, knowledge_core().visible_vault_ids(store, tenant))
        except Exception:
            raise HTTPException(503, "文档目录暂不可用。") from None

    @router.delete("/rag/documents/{source_id}")
    def remove(source_id: str, request: Request, version: str | None = None):
        tenant = principal(request).tenant
        try:
            store = rag.get_store(offline_only=True)
            row = _document(store, tenant, source_id, knowledge_core().visible_vault_ids(store, tenant), version)
            if row.origin == "media":
                raise HTTPException(409, "媒体索引由媒体库维护。")
            acknowledge_before_delete(tenant, row)
            if not store.delete(tenant, row.document_id, expected_version=row.fingerprint):
                raise HTTPException(409, _errors["DOCUMENT_CHANGED"])
            return {"deleted": True, "source_id": source_id}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "删除失败，请刷新后重试。") from None

    @router.post("/rag/documents/{source_id}/reindex")
    def reindex(source_id: str, request: Request, version: str | None = None):
        tenant = principal(request).tenant
        try:
            store = rag.get_store()
            core = knowledge_core()
            row = _document(store, tenant, source_id, core.visible_vault_ids(store, tenant), version)
            parts = (core.MarkdownTextSplitter(chunk_size=900, chunk_overlap=120).split_text(row.body)
                     if row.origin == "vault" else rag.split_text(row.body))
            store.put_parts(tenant, row.document_id, row.title, row.body, parts, origin=row.origin,
                            relative_path=row.relative_path, input_fields=row.input_fields, source_id=source_id,
                            force_reindex=True, expected_version=row.fingerprint)
            return {"reindexed": True, "source_id": source_id, "chunk_count": len(parts)}
        except HTTPException:
            raise
        except rag.DocumentChanged:
            raise HTTPException(409, _errors["DOCUMENT_CHANGED"]) from None
        except Exception as exc:
            if isinstance(exc, ValueError) and exc.args == ("tenant_chunk_limit_exceeded",):
                raise HTTPException(409, _errors["TENANT_CHUNK_LIMIT_EXCEEDED"]) from None
            raise HTTPException(503, _errors["INDEX_FAILED"]) from None

    @router.get("/knowledge/sync")
    def sync_status(request: Request):
        tenant = principal(request).tenant
        if tenant != knowledge_core().vault_tenant():
            return {"status": "disabled", "last_success_at": None, "stats": {}}
        try:
            state = rag.get_store(offline_only=True).sync_snapshot(tenant)
            state.pop("manifest")
            return state
        except Exception:
            raise HTTPException(503, "暂时无法读取同步状态。") from None

    @router.post("/knowledge/sync", status_code=202)
    def sync(request: Request, background: BackgroundTasks):
        tenant = principal(request).tenant
        core = knowledge_core()
        if tenant != core.vault_tenant():
            raise HTTPException(404, "此工作区没有可同步的笔记目录。")
        try:
            store = rag.get_store(offline_only=True)
            generation = store.begin_sync(tenant)
        except rag.SyncBusy:
            raise HTTPException(409, "当前租户正在同步，请稍后查看进度。") from None
        except Exception:
            raise HTTPException(503, "暂时无法启动同步。") from None
        background.add_task(_sync, core, store, tenant, generation)
        return {"status": "running"}

    return router
