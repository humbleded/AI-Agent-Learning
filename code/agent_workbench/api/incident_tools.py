"""Client-side MCP policy. Discovery cannot grant new permissions or relax schemas."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from time import perf_counter
from typing import Literal
from uuid import uuid4

import anyio
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Service(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    service: Literal["payment"]


class LogRequest(Service):
    limit: int = Field(default=5, ge=1, le=10)


class Result(Service):
    source: Literal["bundled_demo", "operator_snapshot"]


class Observation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    event: Literal["request_timeout", "pool_wait", "http_5xx", "request_ok"]
    count: int = Field(ge=1, le=1_000_000)


class Logs(Result):
    events: list[Observation] = Field(max_length=10)


class Configuration(Result):
    request_timeout_ms: int = Field(ge=1, le=120_000)
    db_pool_size: int = Field(ge=1, le=1000)


class Health(Result):
    health: Literal["healthy", "degraded", "unavailable", "unknown"]


@dataclass(frozen=True)
class ToolPolicy:
    arguments: type[Service]
    result: type[Result]
    timeout_seconds: int = 4


POLICIES = {
    "service_logs": ToolPolicy(LogRequest, Logs),
    "config_snapshot": ToolPolicy(Service, Configuration),
    "health_status": ToolPolicy(Service, Health),
}


class ToolError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def validate_result(response, policy, params, source):
    try:
        if response.isError:
            raise ToolError("tool_unavailable")
        data = response.structuredContent
        if data is None:
            if len(response.content) != 1 or len(response.content[0].text) > 4096:
                raise ToolError("tool_result_invalid")
            data = json.loads(response.content[0].text)
        checked = policy.result.model_validate(data)
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise ToolError("tool_result_invalid") from None
    if checked.source != source or (isinstance(checked, Logs) and len(checked.events) > params.limit):
        raise ToolError("tool_result_invalid")
    return checked.model_dump()


async def invoke(session, name, args, source):
    policy = POLICIES.get(name)
    if policy is None:
        raise ToolError("tool_denied")
    try:
        params = policy.arguments.model_validate(args)
    except ValidationError:
        raise ToolError("tool_arguments_invalid") from None
    try:
        with anyio.fail_after(policy.timeout_seconds):
            response = await session.call_tool(
                name, params.model_dump(), read_timeout_seconds=timedelta(seconds=policy.timeout_seconds)
            )
    except TimeoutError:
        raise ToolError("tool_timeout") from None
    except McpError as exc:
        raise ToolError("tool_timeout" if exc.error.code == 408 else "tool_protocol_error") from None
    except (ValidationError, RuntimeError):
        raise ToolError("tool_result_invalid") from None
    except Exception:
        raise ToolError("tool_transport_error") from None
    return validate_result(response, policy, params, source)


async def read_tool(session, name, args, source, trace, span):
    """Persist only allowlisted metadata in the run audit and per-request trace."""
    started = perf_counter()
    safe_name = name if name in POLICIES else "unknown_tool"
    event = {"kind": "tool", "name": safe_name, "call_id": uuid4().hex,
             "started_at": datetime.now(timezone.utc).isoformat(), "policy": "payment_readonly",
             "outcome": "failed", "error_code": "tool_timeout"}
    trace.append(event)
    try:
        with span("tool", safe_name) as record:
            try:
                data = await invoke(session, name, args, source)
            except ToolError as error:
                record["code"] = event["error_code"] = error.code
            else:
                record["source_ids"] = [name]
                event.update(outcome="ok", source=data["source"], error_code=None)
                return data
        raise ToolError(event["error_code"])
    finally:
        event["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
