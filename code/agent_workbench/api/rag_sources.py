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


def sample_parts(path, raw):
    if path.suffix.lower() != ".pdf":
        return split_text(raw.decode("utf-8-sig"))
    import pypdfium2 as pdfium
    parts = []
    # PDFium is not thread safe; always close pages/text handles before the owning document.
    with _sample_lock, pdfium.PdfDocument(raw) as pdf:
        for page in pdf:
            try:
                text = page.get_textpage()
                try:
                    parts.extend(split_text(text.get_text_bounded()))
                finally:
                    text.close()
            finally:
                page.close()
    return parts


def import_samples(tenant, *, offline_only=False):
    store = get_store(offline_only)
    saved = store.catalog(tenant, "sample")
    results, errors = [], []
    for filename, (title, version) in SAMPLES.items():
        path = SAMPLE_DIR / filename
        doc_id = "sample:" + path.stem
        try:
            raw = path.read_bytes()
            fields = {"source": filename, "content_hash": sha256(raw).hexdigest(), "title": title, "version": version,
                      "processing_version": "native-text-v1", "tokenizer": "unicode-character", "max_tokens": 900}
            old = saved.get(doc_id)
            metadata = dict(title=title, tenant=tenant, document_id=doc_id, source=filename, version=version)
            if old and old["input_fields"] == fields and old["provider"] == store.embedding.name:
                parts = store.read_parts(tenant, doc_id)
            else:
                parts = sample_parts(path, raw) if raw.strip() else []
                if not parts:
                    errors.append({"tenant": tenant, "document_id": doc_id, "file_name": filename,
                                   "code": "EMPTY_CONTENT", "message": "文件没有可提取正文。"})
                    continue
        except (OSError, ValueError, RuntimeError):
            errors.append({"tenant": tenant, "document_id": doc_id, "file_name": filename,
                           "code": "PARSE_FAILED", "message": "文件无法读取或解析。"})
            continue
        if not old or old["input_fields"] != fields or old["provider"] != store.embedding.name:
            store.put_parts(tenant, doc_id, title, "\n\n".join(parts), parts, origin="sample",
                            relative_path=filename, input_fields=fields)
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
