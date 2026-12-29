import os
import secrets
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import select

import coach_tools
import db

METRICS = frozenset(
    {
        "steps",
        "activeCalories",
        "heartRate",
        "restingHeartRate",
        "hrv",
        "sleep",
        "oxygen",
        "weight",
        "workout",
    }
)
LOG_KINDS = frozenset({"nutrition", "workouts", "weights"})
MAX_SAMPLE_LIMIT = 500
MAX_LOG_LIMIT = 200
MAX_RANGE_DAYS = 31


def _date_window(start_date: str, end_date: str) -> tuple[date, date]:
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
    except (TypeError, ValueError) as exc:
        raise ValueError("Dates must use ISO format (YYYY-MM-DD)") from exc
    if start.isoformat() != start_date or end.isoformat() != end_date:
        raise ValueError("Dates must use ISO format (YYYY-MM-DD)")
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise ValueError("Date range cannot exceed 31 days")
    return start, end


def _zone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError("time_zone must be a valid IANA time zone") from exc


def _limit(value: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")
    return value


class BearerAuthASGI:
    """Turns strangers away before a byte of what they send is read, so they cannot fill the memory."""

    def __init__(self, app: Callable, api_token: str, open_paths: tuple[str, ...] = ()):
        self.app = app
        self.api_token = api_token
        self.open_paths = open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return
        authorization = dict(scope.get("headers", [])).get(b"authorization", b"")
        expected = f"Bearer {self.api_token}".encode()
        if not secrets.compare_digest(authorization, expected):
            scope.setdefault("log", {})["reason"] = "Authentication required"
            body = b'{"detail":"Authentication required"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        scope["signed_in"] = True
        await self.app(scope, receive, send)


def create_mcp_app(api_token: str):
    server = MCPServer("FitnessBridge")

    @server.tool()
    def get_metric_samples(
        metric: str,
        start_date: str,
        end_date: str,
        time_zone: str = "UTC",
        limit: int = MAX_SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        """Raw rows from every source, which overlap: do not sum them. Use the daily summary for totals."""
        if metric not in METRICS:
            raise ValueError("Unknown metric")
        start, end = _date_window(start_date, end_date)
        zone = _zone(time_zone)
        row_limit = _limit(limit, MAX_SAMPLE_LIMIT)
        lower = datetime.combine(start, time.min, tzinfo=zone)
        upper = datetime.combine(end + timedelta(days=1), time.min, tzinfo=zone)
        query = (
            select(db.samples)
            .where(
                db.samples.c.metric == metric,
                db.samples.c.start >= lower,
                db.samples.c.start < upper,
            )
            .order_by(db.samples.c.start, db.samples.c.uuid)
            .limit(row_limit)
        )
        with db.engine.connect() as conn:
            rows = conn.execute(query).all()
        return [
            {
                "metric": row.metric,
                "id": str(row.uuid),
                "start": row.start.astimezone(zone).isoformat(),
                "end": row.end.astimezone(zone).isoformat(),
                "source": row.source,
                "unit": row.unit,
                "value": row.value,
                "stage": row.stage,
                "workout": row.workout,
            }
            for row in rows
        ]

    @server.tool()
    def get_logged_entries(
        kind: str, start_date: str, end_date: str, limit: int = MAX_LOG_LIMIT
    ) -> list[dict[str, Any]]:
        if kind not in LOG_KINDS:
            raise ValueError("Unknown log kind")
        start, end = _date_window(start_date, end_date)
        row_limit = _limit(limit, MAX_LOG_LIMIT)
        query = (
            select(db.logs)
            .where(
                db.logs.c.kind == kind,
                db.logs.c.date >= start,
                db.logs.c.date <= end,
            )
            .order_by(db.logs.c.date, db.logs.c.id)
            .limit(row_limit)
        )
        with db.engine.connect() as conn:
            rows = conn.execute(query).all()
        return [
            {"id": row.id, "kind": row.kind, "date": row.date.isoformat(), "data": row.data}
            for row in rows
        ]

    @server.tool()
    def get_goals() -> dict[str, Any]:
        with db.engine.connect() as conn:
            goals = conn.scalar(select(db.goals.c.data).where(db.goals.c.id == 1))
        return goals or {}

    # The coach's own lookups, in the app's corrected numbers.
    for function in coach_tools.FUNCTIONS:
        server.tool()(function)

    hosts = [
        value.strip()
        for value in os.getenv(
            "MCP_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver,test"
        ).split(",")
        if value.strip()
    ]
    origins = [
        value.strip()
        for value in os.getenv(
            "MCP_ALLOWED_ORIGINS",
            "http://localhost:8081,http://127.0.0.1:8081",
        ).split(",")
        if value.strip()
    ]
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp", transport_security=transport_security
    )
    app = BearerAuthASGI(mcp_app, api_token)
    app.mcp_server = server
    app.tools = {
        "get_metric_samples": get_metric_samples,
        "get_logged_entries": get_logged_entries,
        "get_goals": get_goals,
        **{function.__name__: function for function in coach_tools.FUNCTIONS},
    }
    return app
