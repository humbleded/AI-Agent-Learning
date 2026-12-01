"""Read-only stdio MCP server for a single operator-selected incident snapshot."""

import logging
import os
from functools import cache
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field


server = FastMCP("workbench-incident")
logger = logging.getLogger("workbench.incident.audit")
Service = Literal["payment"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Observation(StrictModel):
    event: Literal["request_timeout", "pool_wait", "http_5xx", "request_ok"]
    count: int = Field(ge=1, le=1_000_000)


class Configuration(StrictModel):
    request_timeout_ms: int = Field(ge=1, le=120_000)
    db_pool_size: int = Field(ge=1, le=1000)


class Snapshot(StrictModel):
    service: Service
    logs: list[Observation] = Field(max_length=100)
    config: Configuration
    health: Literal["healthy", "degraded", "unavailable", "unknown"]


DEMO = Snapshot.model_validate({
    "service": "payment",
    "logs": [{"event": "request_timeout", "count": 1}, {"event": "pool_wait", "count": 1}],
    "config": {"request_timeout_ms": 1000, "db_pool_size": 20}, "health": "degraded",
})


@cache
def load_snapshot() -> tuple[Snapshot, str]:
    """One stdio session observes one immutable version across all three reads."""
    source = os.environ.get("WORKBENCH_INCIDENT_SNAPSHOT")
    if not source:
        return DEMO, "bundled_demo"
    with Path(source).open("rb") as stream:
        raw = stream.read(32_769)
    if len(raw) > 32_768:
        raise ValueError("snapshot_too_large")
    return Snapshot.model_validate_json(raw), "operator_snapshot"


def read_snapshot(tool: str) -> tuple[Snapshot, str]:
    try:
        snapshot, origin = load_snapshot()
    except (OSError, ValueError):
        logger.warning("incident_read tool=%s outcome=invalid_snapshot", tool)
        raise ValueError("snapshot_unavailable") from None
    logger.info("incident_read tool=%s source=%s outcome=ok", tool, origin)
    return snapshot, origin


@server.tool()
def service_logs(service: Service, limit: Annotated[int, Field(ge=1, le=10)] = 5) -> dict:
    """Read bounded, structured events for the selected service."""
    snapshot, source = read_snapshot("service_logs")
    return {"source": source, "service": service,
            "events": [entry.model_dump() for entry in snapshot.logs[-limit:]]}


@server.tool()
def config_snapshot(service: Service) -> dict:
    """Read timeout and pool size from the same diagnostic snapshot."""
    snapshot, source = read_snapshot("config_snapshot")
    return {"source": source, "service": service, **snapshot.config.model_dump()}


@server.tool()
def health_status(service: Service) -> dict:
    """Read the service health recorded in the snapshot."""
    snapshot, source = read_snapshot("health_status")
    return {"source": source, "service": service, "health": snapshot.health}


if __name__ == "__main__":
    server.run(transport="stdio")
