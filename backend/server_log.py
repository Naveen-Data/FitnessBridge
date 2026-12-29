"""Server logs as one JSON object per line, for OCI Logging to collect.

The files hold no health data, tokens, search words or error messages, only what is needed to find a fault.
"""

import json
import logging
import os
import time
import traceback
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

log = logging.getLogger("fitnessbridge")


def fault(exc):
    """What failed and where. The message stays out: a database error quotes the values it was given."""
    chain = []
    while exc and len(chain) < 5:
        frames = traceback.extract_tb(exc.__traceback__)[-8:]
        chain.append({
            "type": type(exc).__name__,
            "at": [f"{os.path.basename(frame.filename)}:{frame.lineno} {frame.name}" for frame in frames],
        })
        exc = exc.__cause__ or exc.__context__
    return chain


class JsonLines(logging.Formatter):
    def format(self, record):
        line = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname, "message": record.getMessage().strip(), **getattr(record, "facts", {}),
        }
        if record.exc_info and record.exc_info[1]:
            line["error"] = fault(record.exc_info[1])
        return json.dumps(line, ensure_ascii=False, default=str)


def start(name):
    """Write this process's logs to LOG_DIR as well. Without LOG_DIR they only go to the console."""
    # Its lines hold whole web addresses, with search words and the USDA key in them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.setLevel(logging.INFO)
    if not os.getenv("LOG_DIR"):
        return
    try:
        # Old files end in a number, so a collector reading *.log takes each line once.
        handler = RotatingFileHandler(os.path.join(os.environ["LOG_DIR"], name + ".log"), maxBytes=5_000_000, backupCount=3)
    except OSError as exc:
        log.warning("Logs are not kept: %s", type(exc).__name__)  # not worth stopping the app for
        return
    handler.setFormatter(JsonLines())
    log.propagate = False  # the console would show each request a second time
    # Only our own and the web server's: other libraries may write anything.
    for logger in ("fitnessbridge", "uvicorn", "zepp.scheduler"):
        logging.getLogger(logger).addHandler(handler)


class RequestLog:
    """One line for each request: which route, how it ended and how long it took."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        began, status = time.perf_counter(), 500

        async def watch(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watch)
        finally:
            # The route's pattern, not the address: that can hold a barcode or whatever a stranger typed.
            route = getattr(scope.get("route"), "path", None) or "(no such page)"
            if route != "/health" or status >= 400:
                level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
                facts = {"method": scope["method"], "route": route, "status": status, "ms": round((time.perf_counter() - began) * 1000)}
                log.log(level, "request", extra={"facts": facts})
