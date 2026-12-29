"""Server logs as one JSON object per line, for OCI Logging to collect.

They say what happened, where and how long it took. Health figures, foods, search words and what was said are
never handed to the log, and every line is masked on its way out in case something private slips in.
"""

import json
import logging
import os
import re
import time
import traceback
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from secrets import token_hex
from urllib.parse import parse_qsl, unquote, urlsplit

log = logging.getLogger("fitnessbridge")
# The same on every line one request or sync step led to.
trace = ContextVar("trace", default=None)

# Parameters whose values help find a fault and say nothing private. Others are named, their values hidden.
PLAIN = {"date", "start", "end", "days", "period", "timeZone"}
# Lines a minute about requests without the token. Bots must not fill the disk or the log service.
STRANGERS = 20
HIDDEN = "***"
PRIVATE = re.compile(
    r"(?i:bearer|basic)\s+\S+"  # a login header
    r"|(?<=://)[^/\s@]+@"  # a login inside an address
    r"|(?<=[?&])[^=&\s]+=[^&\s\"']+"  # what follows ? in an address
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"  # email
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"  # network address
    r"|(?<![\w-])\+?\d(?:[ -]?\d){9,}(?![\w-])"  # phone and card numbers, spaced or not
    r"|(?<![\w-])\d{7,}(?![\w-])"  # account IDs and barcodes
    r"|(?<![\w-])(?=[\w-]*\d)[\w-]{40,}(?![\w-])"  # keys and tokens
)


def _secrets():
    """This server's own keys, tokens and passwords, hidden whatever they look like."""
    found = {value for name, value in os.environ.items() if re.search("TOKEN|KEY|SECRET|PASSWORD|USER_ID|EMAIL|DATABASE_URL", name)}
    password = urlsplit(os.getenv("DATABASE_URL", "")).password or ""
    return sorted((value for value in found | {password, unquote(password)} if len(value) >= 5), key=len, reverse=True)


def mask(value, known=()):
    if isinstance(value, dict):
        return {mask(str(key), known): mask(item, known) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask(item, known) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    for secret in known:
        text = text.replace(secret, HIDDEN)
    text = PRIVATE.sub(HIDDEN, text)
    return text if len(text) <= 500 else text[:500] + "…"


def fault(exc):
    """What failed and where. An error's own message stays out: it can quote the value that caused it."""
    chain = []
    while exc and len(chain) < 5:
        frames = traceback.extract_tb(exc.__traceback__)
        ours = [frame for frame in frames if "/lib/python" not in frame.filename]
        item = {"type": type(exc).__name__, "at": [
            f"{os.path.basename(frame.filename)}:{frame.lineno} {frame.name}: {frame.line}"
            for frame in (ours[-8:] + [frame for frame in frames[-1:] if frame not in ours])
        ]}
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        if status:
            item["status"] = status
        # A database error's parts name the rule or column that was broken, without the row.
        diag = getattr(exc, "diag", None)
        item |= {name: getattr(diag, name) for name in ("sqlstate", "table_name", "column_name", "constraint_name") if getattr(diag, name, None)}
        chain.append(item)
        exc = exc.__cause__ or exc.__context__
    return chain


class JsonLines(logging.Formatter):
    def __init__(self):
        super().__init__()
        self.known = _secrets()

    def format(self, record):
        line = {"level": record.levelname, "message": record.getMessage().strip(), "id": trace.get(), **getattr(record, "facts", {})}
        if record.exc_info and record.exc_info[1]:
            line["error"] = fault(record.exc_info[1])
        line = {key: value for key, value in line.items() if value is not None}
        when = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        return json.dumps({"time": when, **mask(line, self.known)}, ensure_ascii=False)


def _keep_message_private(record):
    """The console prints an unexpected error's message; ours are found by what fault() says instead."""
    if record.exc_info and record.exc_info[1]:
        record.facts = {**getattr(record, "facts", {}), "error": fault(record.exc_info[1])}
        record.exc_info = record.exc_text = None
    return True


def note(message, level=logging.INFO, **facts):
    log.log(level, message, extra={"facts": facts})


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
    logging.getLogger("uvicorn.error").addFilter(_keep_message_private)
    # Only our own and the web server's: other libraries may write anything.
    for logger in ("fitnessbridge", "uvicorn", "zepp.scheduler"):
        logging.getLogger(logger).addHandler(handler)


@contextmanager
def outside(service, call=None):
    """Log one call to another service: how it ended and how long it took. The caller may add facts."""
    facts, began = {"service": service, "call": call}, time.perf_counter()
    try:
        yield facts
    except Exception as exc:
        note("outside call failed", logging.ERROR, **facts, ms=_since(began), error=fault(exc))
        raise
    note("outside call", **facts, ms=_since(began))


def carry(function):
    """The same function for another thread, still logging under this request's id."""
    context = copy_context()
    return lambda *args: context.copy().run(function, *args)


def _since(began):
    return round((time.perf_counter() - began) * 1000)


class RequestLog:
    """One line for each request: which route, how it ended, why it was refused and how long it took."""

    def __init__(self, app):
        self.app = app
        self.minute = self.strangers = 0

    def _room(self, extra):
        """Whether this minute has room for a stranger's line. The next minute's first line says how many were left out."""
        minute = int(time.monotonic() // 60)
        if minute != self.minute:
            if self.strangers > STRANGERS:
                extra["leftOut"] = self.strangers - STRANGERS
            self.minute, self.strangers = minute, 0
        self.strangers += 1
        return self.strangers <= STRANGERS

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        began, status, ident = time.perf_counter(), 500, token_hex(4)
        trace.set(ident)
        extra = scope["log"] = {}  # the error handlers add the reason here

        async def watch(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": [*message.get("headers", []), (b"x-request-id", ident.encode())]}
            await send(message)

        try:
            await self.app(scope, receive, watch)
        except Exception as exc:
            extra["error"] = fault(exc)
            raise
        finally:
            # The route's pattern, not the address: that can hold a barcode or whatever a stranger typed.
            route = getattr(scope.get("route"), "path", None) or ("(no such page)" if scope.get("signed_in") else "(not signed in)")
            if (route != "/health" or status >= 400) and (scope.get("signed_in") or self._room(extra)):
                asked = parse_qsl(scope["query_string"].decode("latin-1"), keep_blank_values=True)[:10]
                sent = dict(scope["headers"]).get(b"content-length", b"").decode("latin-1")
                note(
                    "request", logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO,
                    method=scope["method"], route=route, status=status, ms=_since(began),
                    query={key: value if key in PLAIN else HIDDEN for key, value in asked} or None,
                    bytesIn=int(sent) if sent.isdecimal() else None, **extra,
                )
