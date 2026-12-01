r"""R6-01 工程文档导入流水线：解析切分、补齐元数据、落盘存储与增量更新清理。

运行方式：
    .\.venv\Scripts\python.exe code/stage6/engineering_docs_rag/ingest.py

当前文档导入流程：
    START
      -> load_and_chunk_documents   # 用 Docling 解析并切分 MD / TXT / PDF
      -> enrich_documents           # 校验来源登记，补齐业务字段与稳定片段 ID
      -> prepare_document_records   # 汇总本批新目录卡，同时读回磁盘旧目录卡
      -> store_documents            # 把完整片段写入 .ingest_store/chunks 并按序读回校验
      -> finalize_document_records  # 写目录卡并清理过期旧片段（支持中断续清）
      -> END

本地磁盘落盘结构（均不提交 Git）：
    - .ingest_store/chunks/   ：存放每个片段的完整 Document（键 = chunk_id）
    - .ingest_store/records/  ：存放每份文档的目录卡 JSON（键 = (tenant, document_id) 的哈希）
"""

import hashlib
import json
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import tiktoken
from docling.chunking import HybridChunker
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import NativePdfPipelineOptions
from docling.document_converter import DocumentConverter, NativePdfFormatOption
from docling_core.transforms.chunker.tokenizer.openai import OpenAITokenizer
from langchain_classic.storage import LocalFileStore, create_kv_docstore
from langchain_core.documents import Document
from langchain_docling import DoclingLoader
from langchain_docling.loader import ExportType
from langgraph.graph import END, START, StateGraph
from docling.exceptions import ConversionError


# 默认教学样本路径与工作台预览用的单文档基础信息
SAMPLE_PATH = Path(__file__).resolve().parent / "sample_docs" / "quickstart.md"
DOCUMENT_INFO = {"title": "工单服务：快速开始", "version": "1.0"}

# 已登记文档白名单：文件路径 -> 标题、业务版本、稳定文档编号和所属团队。
# 只有登记在此表里的文件才允许导入，防止把任意路径或未授权文件塞进流程。
DOCUMENT_CATALOG = {
    str(SAMPLE_PATH): {
        "title": "工单服务：快速开始",
        "version": "1.0",
        "document_id": "demo-team:quickstart",
        "tenant": "demo-team",
    },
    str(SAMPLE_PATH.with_name("config.txt")): {
        "title": "工单服务：配置说明",
        "version": "1.0",
        "document_id": "demo-team:config",
        "tenant": "demo-team",
    },
    str(SAMPLE_PATH.with_name("handover.pdf")): {
        "title": "工单服务：交接手册",
        "version": "1.1",
        "document_id": "demo-team:handover",
        "tenant": "demo-team",
    },
}

# PDF 解析器配置：只提取原生可选中文字，关闭 OCR 和图片导出以加快速度（不覆盖扫描件）。
DOCUMENT_CONVERTER = DocumentConverter(
    format_options={
        InputFormat.PDF: NativePdfFormatOption(
            pipeline_options=NativePdfPipelineOptions(
                generate_page_images=False,
                generate_picture_images=False,
                parser_threads=2,
            )
        )
    }
)

# 切分与指纹计算的公共配置常量（任意一项变更都会让片段 ID 和导入指纹变化）
TOKENIZER_ENCODING = "cl100k_base"  # 本地 token 计数规则（不调用外部 API）
CHUNK_MAX_TOKENS = 256  # 每个片段的 token 上限（含补入的标题上下文）
PROCESSING_VERSION = "docling-hybrid-v1"  # 解析与切分规则版本号

# 片段落盘目录（目录卡存在同级的 STORE_DIR.parent / "records"）
STORE_DIR = Path(__file__).resolve().parent / ".ingest_store" / "chunks"


class DocumentRecord(TypedDict):
    """单份文档的目录卡结构，用于追踪该文档当前有效片段、待删旧片段与上次指纹。"""

    tenant: str  # 所属团队，用于多团队隔离
    document_id: str  # 稳定文档编号，文档更新版本时保持不变
    chunk_ids: list[str]  # 本次有效片段编号列表，严格按导入顺序排列
    pending_delete_ids: NotRequired[list[str]]  # 尚未清理完的旧片段编号（旧卡可能缺失该键）
    import_fingerprint: NotRequired[dict[str, str | int]]  # 上次成功导入的输入指纹（用于增量跳过）


class FileImportError(TypedDict):
    """本次导入中一份失败资料的身份、显示名称和失败原因。"""

    tenant: str
    document_id: str
    file_name: str  # 只用于显示，同名资料由 tenant 和 document_id 区分
    code: Literal["EMPTY_CONTENT", "PARSE_FAILED"]
    message: str  # 给使用者看的简短原因


class IngestState(TypedDict):
    """LangGraph 导入图在各节点间传递的共享状态。"""

    file_path: list[str]  # 本批要导入的本地文件路径列表
    documents: list[Document]  # 当前阶段的文档片段列表
    document_records: dict[str, DocumentRecord]  # 目录卡键 -> 本次汇总的新目录卡
    previous_document_records: dict[str, DocumentRecord | None]  # 目录卡键 -> 磁盘旧卡（首次为 None）
    import_fingerprints: NotRequired[dict[str, dict[str, str | int]]]  # 目录卡键 -> 本批算好的输入指纹
    reused_chunks_by_path: NotRequired[dict[str, list[Document]]]  # 源路径 -> 已读回、供最终结果使用的片段
    file_errors: NotRequired[list[FileImportError]]  # 按输入顺序记录本批失败文件；旧调用可省略


# 直接运行脚本或工作台示例导入时的默认初始状态
INITIAL_STATE: IngestState = {
    "file_path": list(DOCUMENT_CATALOG),
    "documents": [],
    "document_records": {},
    "previous_document_records": {},
}


def create_chunker() -> HybridChunker:
    """创建 Docling 混合切分器，按标题结构切分并合并同级小片段。"""
    return HybridChunker(
        tokenizer=OpenAITokenizer(
            tokenizer=tiktoken.get_encoding(TOKENIZER_ENCODING),
            max_tokens=CHUNK_MAX_TOKENS,
        ),
        merge_peers=True,
    )


class ImportPlan(TypedDict):
    """解析前分流结果：区分哪些文件需要重解析、哪些可以直接复用旧片段。"""

    paths_to_parse: list[str]  # 需要送进 Docling 重新解析的路径（按输入顺序）
    reused_chunks_by_path: dict[str, list[Document]]  # 可直接跳过解析的路径 -> 读回的旧片段列表
    import_fingerprints: dict[str, dict[str, str | int]]  # 目录卡键 -> 本批所有文件的最新指纹


def plan_import_files(file_paths: list[str]) -> ImportPlan:
    """为 Docling 分出待解析路径，按源路径保留命中片段，按目录卡键保留本批指纹。"""
    # TODO（S4）：按输入顺序给整批文件分流，只读，不调用解析器。
    paths_to_parse = []
    reused_chunks_by_path = {}
    import_fingerprints = {}
    for file_path in file_paths:
      fingerprint = build_import_fingerprint(file_path)  # 先算一份指纹，确保 DOCUMENT_CATALOG 有登记
      tenant , document_id = DOCUMENT_CATALOG[file_path]["tenant"], DOCUMENT_CATALOG[file_path]["document_id"]
      document_key = compute_document_key(tenant, document_id)
      import_fingerprints[document_key] = fingerprint
      reused_chunks= read_reusable_chunks(tenant, document_id, fingerprint)
      if reused_chunks is None:
          paths_to_parse.append(file_path)
      else:
          reused_chunks_by_path[file_path] = reused_chunks
    return {
        "paths_to_parse": paths_to_parse,
        "reused_chunks_by_path": reused_chunks_by_path,
        "import_fingerprints": import_fingerprints,
    }


def load_and_chunk_documents(state: IngestState) -> dict[str, object]:
    """只隔离输入读取与解析错误。损坏的目录卡、存储或切分配置仍应中止。"""
    documents = []
    errors = []
    fingerprints = {}
    reused = {}
    chunker = None
    for source in state["file_path"]:
        if source not in DOCUMENT_CATALOG:
            raise ValueError("unregistered_source")
        info = DOCUMENT_CATALOG[source]
        try:
            fingerprint = build_import_fingerprint(source)
        except OSError:
            errors.append(_file_error(source, "PARSE_FAILED"))
            continue
        key = compute_document_key(info["tenant"], info["document_id"])
        cached = read_reusable_chunks(info["tenant"], info["document_id"], fingerprint)
        if cached is not None:
            fingerprints[key] = fingerprint
            reused[source] = cached
            continue
        if chunker is None:
            chunker = create_chunker()
        try:
            path = Path(source)
            empty = path.stat().st_size == 0
            if not empty and path.suffix.lower() in (".md", ".txt"):
                empty = not path.read_text(encoding="utf-8-sig").strip()
            parsed = [] if empty else DoclingLoader(
                file_path=source, export_type=ExportType.DOC_CHUNKS,
                converter=DOCUMENT_CONVERTER, chunker=chunker,
            ).load()
        except (ConversionError, OSError, ValueError, RuntimeError):
            errors.append(_file_error(source, "PARSE_FAILED"))
            continue
        if any(part.metadata.get("source") != source for part in parsed):
            raise ValueError("invalid_parser_source")
        usable = [part for part in parsed if part.page_content.strip()]
        if not usable:
            errors.append(_file_error(source, "EMPTY_CONTENT"))
            continue
        documents.extend(usable)
        fingerprints[key] = fingerprint
    return {"documents": documents, "import_fingerprints": fingerprints,
            "reused_chunks_by_path": reused, "file_errors": errors}


def _file_error(source: str, code: Literal["EMPTY_CONTENT", "PARSE_FAILED"]) -> FileImportError:
    info = DOCUMENT_CATALOG[source]
    return {"tenant": info["tenant"], "document_id": info["document_id"], "file_name": Path(source).name,
            "code": code, "message": "文件没有可提取正文。" if code == "EMPTY_CONTENT" else "文件无法读取或解析。"}


def compute_content_hash(file_path: str) -> str:
    """读取原文件二进制字节，返回 64 位 SHA-256 十六进制摘要。"""
    with Path(file_path).open("rb") as file_obj:
        digest = hashlib.file_digest(file_obj, "sha256")
    fingerprint = digest.hexdigest()
    return fingerprint


def build_import_fingerprint(file_path: str) -> dict[str, str | int]:
    """在解析前收集单份已登记文件的 7 项指纹信息（只读，不触发解析或写盘）。

    只要原文件字节、登记元数据（标题/版本）或切分配置中任意一项变化，指纹就会不同。
    """
    if file_path not in DOCUMENT_CATALOG:
        raise ValueError(f"Source {file_path} not found in DOCUMENT_CATALOG")
    info = DOCUMENT_CATALOG[file_path]
    return {
        "source": file_path,
        "content_hash": compute_content_hash(file_path),
        "title": info["title"],
        "version": info["version"],
        "processing_version": PROCESSING_VERSION,
        "tokenizer": TOKENIZER_ENCODING,
        "max_tokens": CHUNK_MAX_TOKENS,
    }


def compute_chunk_id(metadata: dict[str, object]) -> str:
    """基于团队、文档编号、内容摘要、文档内序号和切分配置，生成确定的片段 SHA-256 编号。"""
    chunk_id_data = {
        "tenant": metadata["tenant"],
        "document_id": metadata["document_id"],
        "content_hash": metadata["content_hash"],
        "chunk_index": metadata["chunk_index"],
        "processing_version": PROCESSING_VERSION,
        "tokenizer": TOKENIZER_ENCODING,
        "max_tokens": CHUNK_MAX_TOKENS,
    }
    chunk_id_json = json.dumps(
        chunk_id_data,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(chunk_id_json).hexdigest()


def enrich_documents(state: IngestState) -> dict[str, list[Document]]:
    """补业务信息：校验每片来源是否已登记，按 (tenant, document_id) 独立编号并补齐业务字段。

    返回全新复制的 Document 列表，不原地修改上游节点的对象。
    """
    chunk_index_counter: dict[tuple[str, str], int] = {}
    documents = []
    for doc in state["documents"]:
        if "source" not in doc.metadata:
            raise ValueError("Document metadata missing 'source' key")
        source = doc.metadata["source"]
        if source not in DOCUMENT_CATALOG:
            raise ValueError(f"Source {source} not found in DOCUMENT_CATALOG")
        info = DOCUMENT_CATALOG[source]
        metadata = {
            **doc.metadata,
            "title": info["title"],
            "version": info["version"],
            "document_id": info["document_id"],
            "tenant": info["tenant"],
            "content_hash": compute_content_hash(source),
            "chunk_index": chunk_index_counter.get((info["tenant"], info["document_id"]), 0),
        }
        chunk_index_counter[(info["tenant"], info["document_id"])] = (
            chunk_index_counter.get((info["tenant"], info["document_id"]), 0) + 1
        )
        metadata["chunk_id"] = compute_chunk_id(metadata)
        chunk_id = metadata["chunk_id"]
        documents.append(doc.model_copy(update={"metadata": metadata, "id": chunk_id}))
    return {
      "documents": documents, 
      }


def store_documents(state: IngestState) -> dict[str, list[Document]]:
    """保存片段：把所有片段写入 STORE_DIR，再按原顺序从磁盘读回核验，缺片即报错。"""
    if not state["documents"]:
        return {"documents": []}
    store = create_kv_docstore(LocalFileStore(STORE_DIR))
    store.mset([(doc.id, doc) for doc in state["documents"]])
    documents = store.mget([doc.id for doc in state["documents"]])
    if None in documents:
        raise ValueError("Some documents are missing after reading from the store")
    return {"documents": documents}


def compute_document_key(tenant: str, document_id: str) -> str:
    """由 (tenant, document_id) 计算目录卡在磁盘上的唯一文件名键（SHA-256）。"""
    record = {
        "tenant": tenant,
        "document_id": document_id,
    }
    record_json = json.dumps(record, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(record_json.encode("utf-8")).hexdigest()


def write_document_record(record: dict[str, object]) -> dict[str, object]:
    """将单张目录卡以 JSON 写入 records 目录，并从磁盘重新读回解码后返回。"""
    key = compute_document_key(record["tenant"], record["document_id"])
    # 目录卡是纯 JSON 字典，直接用 LocalFileStore 存字节（区别于存 Document 的 create_kv_docstore）
    store = LocalFileStore(STORE_DIR.parent / "records")
    record_json = json.dumps(record, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    store.mset([(key, record_json.encode("utf-8"))])
    read_back = store.mget([key])
    if read_back[0] is None:
        raise ValueError("Record is missing after reading from the store")
    return json.loads(read_back[0].decode("utf-8"))


def read_document_record(tenant: str, document_id: str) -> DocumentRecord | None:
    """按 (tenant, document_id) 从 records 目录读取旧目录卡；不存在返回 None，坏 JSON 直接报错。"""
    key = compute_document_key(tenant, document_id)
    store = LocalFileStore(STORE_DIR.parent / "records")
    read_back = store.mget([key])
    if read_back[0] is None:
        return None
    return json.loads(read_back[0].decode("utf-8"))


def read_reusable_chunks(
    tenant: str, document_id: str, current_fingerprint: dict[str, str | int]
) -> list[Document] | None:
    """解析前检查旧目录卡：指纹一致、无待删残留且所有片段均能读回时返回旧片段，否则返回 None。"""
    previous_record = read_document_record(tenant, document_id)
    if not previous_record:
        return None
    previous_fingerprint = previous_record.get("import_fingerprint")
    if not previous_fingerprint or previous_fingerprint != current_fingerprint:
        return None
    pending_delete_ids = previous_record.get("pending_delete_ids", [])
    if pending_delete_ids:
        return None
    chunk_ids = previous_record.get("chunk_ids", [])
    if not chunk_ids:
        return None
    store = create_kv_docstore(LocalFileStore(STORE_DIR))
    chunks = store.mget(chunk_ids)
    if None in chunks:
        return None
    return chunks


def prepare_document_records(state: IngestState) -> dict[str, object]:
    """准备目录卡：按文档汇总本次新目录卡（可选附带指纹），并每份只读一次对应旧目录卡。

    纯只读准备步骤，不写卡也不删片段。
    """
    document_records: dict[str, DocumentRecord] = {}
    previous_document_records: dict[str, DocumentRecord | None] = {}
    import_fingerprints = state.get("import_fingerprints", {})
    for doc in state["documents"]:
        tenant = doc.metadata["tenant"]
        document_id = doc.metadata["document_id"]
        key = compute_document_key(tenant, document_id)
        if key not in document_records:
            document_records[key] = {
                "tenant": tenant,
                "document_id": document_id,
                "chunk_ids": [],
            }
            if key in import_fingerprints:
                document_records[key]["import_fingerprint"] = import_fingerprints[key]
            previous_document_records[key] = read_document_record(tenant, document_id)
        document_records[key]["chunk_ids"].append(doc.id)
    return {
        "document_records": document_records,
        "previous_document_records": previous_document_records,
    }


def build_ingest_graph():
    """组装并编译文档导入流程图。"""
    graph = StateGraph(IngestState)
    graph.add_node("load_and_chunk_documents", load_and_chunk_documents)
    graph.add_node("enrich_documents", enrich_documents)
    graph.add_node("store_documents", store_documents)
    graph.add_node("prepare_document_records", prepare_document_records)
    graph.add_node("finalize_document_records", finalize_document_records)
    graph.add_edge(START, "load_and_chunk_documents")
    graph.add_edge("load_and_chunk_documents", "enrich_documents")
    graph.add_edge("enrich_documents", "prepare_document_records")
    graph.add_edge("prepare_document_records", "store_documents")
    graph.add_edge("store_documents", "finalize_document_records")
    graph.add_edge("finalize_document_records", END)
    return graph.compile()


def finalize_document_records(state: IngestState) -> dict[str, object]:
    """收尾清理：先落盘带待删清单的新目录卡，再删过期片段，最后清空待删清单并复核。

    即使删到一半发生磁盘异常，重跑时也能靠盘上的 pending_delete_ids 接着清完。
    """
    document_records = state["document_records"]
    previous_document_records = state["previous_document_records"]
    for key, new_card in document_records.items():
        old_card = previous_document_records[key]
        if old_card is None:
            old_ids = []
            pending_ids = []
        else:
            old_ids = old_card["chunk_ids"]
            pending_ids = old_card.get("pending_delete_ids", [])
        current_ids = new_card["chunk_ids"]
        # 合并旧片段与上次未清完的待删编号，排除本次仍在使用的片段并去重
        stale_ids = []
        for chunk_id in old_ids + pending_ids:
            if chunk_id not in current_ids and chunk_id not in stale_ids:
                stale_ids.append(chunk_id)
        card_to_write = {**new_card, "pending_delete_ids": stale_ids}
        read_back = write_document_record(card_to_write)
        if read_back != card_to_write:
            raise ValueError("读回的目录卡与准备写入的目录卡不一致")
        if stale_ids:
            store = create_kv_docstore(LocalFileStore(STORE_DIR))
            store.mdelete(stale_ids)
            final_card = {**card_to_write, "pending_delete_ids": []}
            final_read_back = write_document_record(final_card)
            if final_read_back != final_card:
                raise ValueError("最终目录卡读回不一致")
    # TODO（S4 接图）：收尾成功后，按本批输入顺序交回命中片段和新片段，保留对应旧卡。
    # 1. 取出快车道传过来的复用片段字典；用 .get 兜底，兼容旧测试里没有这个字段的情况
    reused_chunks_by_path = state.get("reused_chunks_by_path", {})
    #    如果是空的（例如首次全量导入，或者单元测试直接单调收尾函数），
    #    直接返回 {}，保留上游刚存好盘的 documents 和 previous_document_records。
    if not reused_chunks_by_path:
        return {}
    # 2. 把慢车道刚存完盘的新片段，按来源路径 doc.metadata["source"] 分组装进字典
    #    例如：{ "B.md": [B新片1, B新片2] }，这样结构就跟 reused_chunks_by_path 完全一致
    new_chunks_by_path = {}
    for doc in state.get("documents", []):
        source = doc.metadata["source"]
        if source not in new_chunks_by_path:
            new_chunks_by_path[source] = []
        new_chunks_by_path[source].append(doc)
    # 3. 严格按用户最初传入的 state["file_path"] 顺序，把命中片段和新片段拼成一条完整列表
    #    注意用 extend（把列表里的片段逐个展开接进去），不能用 append（否则会嵌套成二维列表）
    merged_documents = []
    for file_path in state["file_path"]:
        if file_path in reused_chunks_by_path:
            merged_documents.extend(reused_chunks_by_path[file_path])
        else:
            merged_documents.extend(new_chunks_by_path.get(file_path, []))
    # 4. 补齐命中文件的旧目录卡：
    #    先浅拷贝一份已有的 previous_document_records（保留刚更新过的 B 的旧卡，不原地改上游字典），
    #    再把跳过解析的命中文件（如 A、C）的旧目录卡从盘上读回来补进去
    merged_previous_records = dict(previous_document_records)
    for file_path in reused_chunks_by_path:
        info = DOCUMENT_CATALOG[file_path]
        key = compute_document_key(info["tenant"], info["document_id"])
        if key not in merged_previous_records:
            merged_previous_records[key] = read_document_record(
                info["tenant"], info["document_id"]
            )
    # 5. 把拼好的整批片段和整批旧目录卡一起写回流程状态
    return {
        "documents": merged_documents,
        "previous_document_records": merged_previous_records,
    }


def delete_document(tenant: str, document_id: str) -> None:
    """整份删除指定文档：先清掉目录卡登记的所有片段，成功后再删除目录卡（支持失败重试）。"""
    document_record = read_document_record(tenant, document_id)
    if document_record is None:
        return
    stale_ids = document_record.get("pending_delete_ids", [])
    chunk_ids = document_record.get("chunk_ids", [])
    all_ids_to_delete = list(set(stale_ids + chunk_ids))
    if all_ids_to_delete:
        store = create_kv_docstore(LocalFileStore(STORE_DIR))
        store.mdelete(all_ids_to_delete)
    document_key = compute_document_key(tenant, document_id)
    store = LocalFileStore(STORE_DIR.parent / "records")
    store.mdelete([document_key])


def main() -> None:
    """本地命令行演示入口：跑通默认三份样本并打印每个片段的 token 数、元数据和页码。"""
    result = build_ingest_graph().invoke(INITIAL_STATE)
    counter = create_chunker().tokenizer

    for index, doc in enumerate(result["documents"], start=1):
        print(f"\n--- 片段 {index} ---\n{doc.page_content}")
        token_count = counter.count_tokens(doc.page_content)
        print("token 数:", token_count)
        print("字符长度:", len(doc.page_content))
        print("metadata:", doc.metadata)
        pages = set()
        items = doc.metadata["dl_meta"]["doc_items"]
        for item in items:
            records = item.get("prov", [])
            for record in records:
                pages.add(record["page_no"])
                print("原始页码:", record["page_no"])
        if not pages:
            print("没有原始页码")
        print("所有原始页码:", sorted(pages))


if __name__ == "__main__":
    main()
