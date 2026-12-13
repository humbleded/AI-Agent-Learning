"""Read approved sources into a tenant catalog. A failed parse never replaces a good version."""
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import threading

from rag_v2 import get_store, split_text

SAMPLE_DIR = Path(__file__).resolve().parents[2] / "stage6/engineering_docs_rag/sample_docs"
SAMPLES = {"quickstart.md": ("工单服务：快速开始", "1.0"), "config.txt": ("工单服务：配置说明", "1.0"),
           "handover.pdf": ("工单服务：交接手册", "1.1")}
_sample_lock = threading.Lock()


class PdfLimit(ValueError):
    pass


def pdf_pages(raw, *, max_pages=200, max_bytes=1024**2):
    import pypdfium2 as pdfium
    pages = []
    remaining = max_bytes
    # PDFium is not thread safe; always close pages/text handles before the owning document.
    with _sample_lock, pdfium.PdfDocument(raw) as pdf:
        if len(pdf) > max_pages:
            raise PdfLimit
        for page in pdf:
            try:
                text = page.get_textpage()
                try:
                    if text.count_chars() > remaining:
                        raise PdfLimit
                    page_text = text.get_text_bounded()
                    remaining -= len(page_text.encode())
                    if remaining < 0:
                        raise PdfLimit
                    pages.append(page_text)
                finally:
                    text.close()
            finally:
                page.close()
    return pages


def sample_parts(path, raw):
    if path.suffix.lower() != ".pdf":
        return split_text(raw.decode("utf-8-sig"))
    return [part for page in pdf_pages(raw) for part in split_text(page)]


def import_samples(tenant, *, offline_only=False, file_names=None):
    store = get_store(offline_only)
    saved = store.catalog(tenant, "sample")
    results, errors = [], []
    for filename, (title, version) in SAMPLES.items():
        if file_names is not None and filename not in file_names:
            continue
        path = SAMPLE_DIR / filename
        doc_id = "sample:" + path.stem
        old = saved.get(doc_id)
        error = {"tenant": tenant, "document_id": doc_id, "file_name": filename,
                 "previous_retained": old is not None}
        try:
            raw = path.read_bytes()
            fields = {"source": filename, "content_hash": sha256(raw).hexdigest(), "title": title, "version": version,
                      "processing_version": "native-text-v1", "tokenizer": "unicode-character", "max_tokens": 900}
            metadata = dict(title=title, tenant=tenant, document_id=doc_id, source=filename, version=version)
            reuse = old and old["input_fields"] == fields and old["provider"] == store.embedding.name
            if not reuse:
                parts = sample_parts(path, raw) if raw.strip() else []
                if not parts:
                    errors.append({**error, "code": "EMPTY_CONTENT", "message": "文件没有可提取正文。"})
                    continue
        except (OSError, ValueError, RuntimeError):
            errors.append({**error, "code": "PARSE_FAILED", "message": "文件无法读取或解析。"})
            continue
        try:
            if reuse:
                parts = store.read_parts(tenant, doc_id)
                if not parts:
                    raise ValueError("missing_index_parts")
            else:
                store.put_parts(tenant, doc_id, title, "\n\n".join(parts), parts, origin="sample",
                                relative_path=filename, input_fields=fields)
        except Exception as exc:
            # Provider and database messages may contain raw content or credentials.
            if isinstance(exc, ValueError) and exc.args == ("tenant_chunk_limit_exceeded",):
                errors.append({**error, "code": "TENANT_CHUNK_LIMIT_EXCEEDED",
                               "message": "租户资料片段已达上限，请释放空间后重试。"})
            else:
                errors.append({**error, "code": "INDEX_FAILED", "message": "文件索引读写失败，请稍后重试。"})
            continue
        results.extend({"page_content": part, "metadata": {**metadata, "chunk_index": i}} for i, part in enumerate(parts))
    return {"documents": results, "count": len(results), "file_errors": errors}


def persist_ingest(result, tenant):
    """Bridge legacy graph results. Only ingest the caller's catalog entries."""
    group = defaultdict(list)
    for part in result["documents"]:
        if part.metadata["tenant"] == tenant:
            group[part.metadata["document_id"]].append(part)
    store = get_store()
    fingerprints = result.get("import_fingerprints", {})
    for doc_id, parts in group.items():
        md = parts[0].metadata
        fields = next((item for item in fingerprints.values() if item.get("source") == md["source"]), {})
        fields = {**fields, "source": Path(md["source"]).name}
        texts = [p.page_content for p in parts]
        store.put_parts(tenant, "import:" + doc_id, md["title"], "\n\n".join(texts), texts, origin="import",
                        relative_path=fields["source"], input_fields=fields)
