"""Authenticated API for the workbench."""

from collections.abc import Iterator
from copy import deepcopy
from functools import cache
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field


CODE_ROOT = Path(__file__).resolve().parents[2]
INCIDENT_PATH = CODE_ROOT / "stage8/incident_change_review_agent/incident_graph.py"
RAG_PATH = CODE_ROOT / "stage6/engineering_docs_rag/ingest.py"
SAMPLE_PATH = RAG_PATH.parent / "sample_docs/quickstart.md"
KNOWLEDGE_PATH = RAG_PATH.parent / "knowledge_agent.py"

API_DIR = Path(__file__).resolve().parent
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from platform_v2 import install_platform, memory_terms, principal
import incident_runs
import telemetry

app = FastAPI(title="Agent 工作台", version="2.0.0")


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError("course_module_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@cache
def incident_core() -> ModuleType:
    return load_module("workbench_incident_core", INCIDENT_PATH)


def rag_core() -> ModuleType:
    # 每次读取当前练习，用户补好函数后无需维护第二份实现。
    return load_module("workbench_rag_core", RAG_PATH)


@cache
def knowledge_core() -> ModuleType:
    return load_module("workbench_knowledge_core", KNOWLEDGE_PATH)


def error_response(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


practice = load_module("workbench_practice", Path(__file__).with_name("practice.py"))
app.include_router(practice.router_for(lambda: knowledge_core()))
app.include_router(incident_runs.router_for(incident_core, span=telemetry.span))
app.include_router(telemetry.router)
install_platform(app)
app.add_middleware(telemetry.TraceMiddleware)


@app.exception_handler(practice.PracticeError)
async def practice_error(request, exc):
    return error_response(exc.status, exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
    if request.url.path.startswith("/api/practice"):
        return error_response(422, "INVALID_INPUT", "请检查练习输入。主题限 1–160 字，作答限 1–4000 字。")
    if request.url.path.startswith("/api/knowledge"):
        return error_response(422, "INVALID_INPUT", "请提供 1–1000 字的问题，并选择有效的检索方式。")
    return error_response(422, "INVALID_INPUT", "输入格式有误，请检查必填字段、类型和长度。")


@app.get("/api/health")
def health() -> dict:
    from rag_providers import providers
    embedding, reranker = providers()
    return {"status": "ok", "modules": [
        {"id": "incidents", "title": "故障诊断与变更评审", "status": "available", "detail": "支持持久化审批和只读工具。"},
        {"id": "rag", "title": "工程文档检索", "status": "ready_to_run", "detail": "支持持久化关键词与向量检索。"}],
        "providers": {"embedding": embedding.name, "rerank": reranker.name}}


PRESETS = (
    {"id": "normal", "title": "支付请求超时", "description": "读取虚构日志，生成根因判断、证据依据和变更评审。", "uses_model": True},
    {"id": "no_signals", "title": "没有告警和日志", "description": "观察证据不足时工作流主动停止；不调用模型。", "uses_model": False},
    {"id": "step_limit", "title": "诊断次数已到上限", "description": "将本次允许的诊断次数设为 0，观察停止分支；不调用模型。", "uses_model": False},
)


def preset_state(preset_id: str) -> dict:
    state = incident_core().build_initial_state(max_steps=0 if preset_id == "step_limit" else 2)
    if preset_id == "no_signals":
        state["alerts"] = []
        state["logs"] = []
    return state


@app.get("/api/incidents/presets")
def incident_presets() -> dict:
    input_fields = ("service", "alerts", "logs", "config_snapshot", "change_request", "max_steps")
    return {"presets": [
        {**preset, "fictional": True, "input": {key: value for key, value in preset_state(preset["id"]).items() if key in input_fields}}
        for preset in PRESETS
    ]}


class IncidentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset_id: Literal["normal", "no_signals", "step_limit"]


def sse(event: str, data: dict) -> str:
    # JSON 编码转义正文换行，确保内容无法制造额外 SSE 事件。
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def incident_events(state: dict) -> Iterator[str]:
    result = deepcopy(state)
    updates = None
    try:
        # 默认生成函数来自原核心；这里只转发真实节点更新，不制作计时进度。
        updates = incident_core().stream_incident_updates(state)
        for part in updates:
            if part.get("type") != "updates" or not isinstance(part.get("data"), dict):
                raise ValueError("unexpected_graph_update")
            for update in part["data"].values():
                for key, value in update.items():
                    if key == "evidence":
                        result[key] = result[key] + value
                    else:
                        result[key] = value
            yield sse("graph_update", part)
        if not result["conclusion"] and not result["stop_reason"]:
            raise ValueError("graph_finished_without_outcome")
        yield sse("final", {key: result[key] for key in ("conclusion", "stop_reason", "evidence", "step_count")})
    except Exception:
        # 不向浏览器返回 Provider 原始异常、请求对象或配置内容。
        telemetry.trace_error("INCIDENT_RUN_FAILED")
        yield sse("error", {"code": "INCIDENT_RUN_FAILED", "message": "本次运行未能完成。请检查后端代码或模型服务后重新运行；本次未执行任何变更。"})
    finally:
        if updates is not None and callable(getattr(updates, "close", None)):
            updates.close()


@app.post("/api/incidents/stream")
def stream_incident(request: IncidentRequest):
    try:
        state = preset_state(request.preset_id)
    except Exception:
        return error_response(503, "INCIDENT_UNAVAILABLE", "故障诊断核心当前不可用，请检查本地依赖或代码。")
    return StreamingResponse(incident_events(state), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/rag/sample")
def rag_sample():
    try:
        return {"file_name": SAMPLE_PATH.name, "content": SAMPLE_PATH.read_text(encoding="utf-8"),
                "metadata": {"source": SAMPLE_PATH.name, "title": "工单服务：快速开始", "version": "1.0"}, "fictional": True}
    except (OSError, UnicodeError):
        return error_response(500, "RAG_SAMPLE_UNAVAILABLE", "教学资料解析预览暂时不可用。")


@app.post("/api/rag/import")
def import_rag(http: Request):
    try:
        return knowledge_core().import_samples(principal(http).tenant)
    except Exception:
        return error_response(503, "RAG_IMPORT_FAILED", "无法保存样本文档，请检查数据库及检索组件。")


class KnowledgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=1000)
    mode: Literal["bm25", "hybrid"] = "hybrid"
    use_memory: bool = False


@app.get("/api/knowledge/status")
def knowledge_status(http: Request):
    try:
        user = principal(http)
        return knowledge_core().knowledge_status(tenant=user.tenant, offline_only=user.role == "guest")
    except Exception:
        return error_response(503, "KNOWLEDGE_UNAVAILABLE", "知识库连接暂不可用，请检查本地目录和知识库组件依赖。")


@app.post("/api/knowledge/stream")
def query_knowledge(request: KnowledgeRequest, http: Request):
    question = request.question.strip()
    if not question:
        return error_response(422, "INVALID_INPUT", "请先输入一个问题。")
    try:
        core = knowledge_core()
    except Exception:
        return error_response(503, "KNOWLEDGE_UNAVAILABLE", "知识库组件暂不可用，请检查后端依赖。")

    user = principal(http)

    def events():
        try:
            memory = memory_terms(user, question) if request.use_memory and user.role != "guest" else []
            for part in core.stream_knowledge(question, mode=request.mode, tenant=user.tenant,
                                              memory_context=memory, offline_only=user.role == "guest"):
                if part["event"] == "error":
                    telemetry.trace_error(part["data"]["code"])
                yield sse(part["event"], part["data"])
        except Exception:
            telemetry.trace_error("KNOWLEDGE_RUN_FAILED")
            yield sse("error", {"code": "KNOWLEDGE_RUN_FAILED", "message": "本次知识库查询意外中断。",
                                "next_step": "请重试；若持续失败，请检查后端运行状态。已找到的片段仍可查看。"})

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/knowledge/source/{source_id}")
def knowledge_source(source_id: str, http: Request):
    try:
        return knowledge_core().read_source(source_id, tenant=principal(http).tenant)
    except (FileNotFoundError, KeyError, ValueError):
        return error_response(404, "SOURCE_NOT_FOUND", "该原文已不在当前读取范围内，或文件已经移动。请重新检索。")
    except Exception:
        return error_response(503, "SOURCE_UNAVAILABLE", "暂时无法读取这份原文，请稍后重试。")
