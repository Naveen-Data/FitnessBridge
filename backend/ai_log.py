"""Records each AI question in Langfuse: what went to the model, every tool call and the answer.

Off until LANGFUSE_PROJECT_ID and LANGFUSE_SECRET_KEY are set. Logging never delays or breaks an answer.
"""

import json
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager

import httpx

import server_log

HOST = "https://cloud.langfuse.com"  # EU; LANGFUSE_HOST picks another region
log = logging.getLogger("uvicorn.error")


def _without_photos(value):
    """The same data with each photo replaced by a note of its size."""
    if isinstance(value, dict):
        return {key: _without_photos(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_photos(item) for item in value]
    if isinstance(value, str) and value.startswith("data:image/"):
        return f"[photo, {len(value) * 3 // 4 // 1024} KB]"
    return value


def _dump(value):
    return value if isinstance(value, str) else json.dumps(_without_photos(value), ensure_ascii=False, default=str)


class Record:
    """One question: a root step and the steps under it."""

    def __init__(self, name):
        self.name, self.trace, self.root, self.spans = name, secrets.token_hex(16), secrets.token_hex(8), []

    @contextmanager
    def step(self, kind, name, sent, model=None, root=False):
        """Time a step. The caller puts what came back in result["output"], and tokens in result["usage"]."""
        # Written down now, because the caller goes on adding to the same list.
        facts = {"type": kind, "input": _dump(sent), "model.name": model}
        result, started, status = {}, time.time_ns(), {}
        try:
            yield result
        except Exception as exc:
            # Only our own messages are fit to leave the server; a database error can quote its query.
            status = {"code": 2, "message": str(exc) if type(exc).__module__ == "ai" else type(exc).__name__}
            raise
        finally:
            facts |= {"output": _dump(result.get("output", "")), "usage_details": result.get("usage") and _dump(result["usage"])}
            attributes = {f"langfuse.observation.{key}": value for key, value in facts.items() if value}
            attributes |= {"langfuse.trace.name": self.name, "langfuse.environment": "production"}
            self.spans.append({
                "traceId": self.trace, "spanId": self.root if root else secrets.token_hex(8),
                **({} if root else {"parentSpanId": self.root}),
                "name": name, "kind": 1, "status": status,
                "startTimeUnixNano": str(started), "endTimeUnixNano": str(time.time_ns()),
                "attributes": [{"key": key, "value": {"stringValue": value}} for key, value in attributes.items()],
            })


@contextmanager
def question(name, asked):
    """Record everything done for one question, then send it in the background."""
    record = Record(name)
    try:
        with record.step("agent", name, asked, root=True) as result:
            yield record, result
    except Exception as exc:
        # The app often shows this as a normal answer, so the request line alone would not tell.
        reason = str(exc) if type(exc).__module__ == "ai" else type(exc).__name__
        server_log.note("AI question failed", logging.WARNING, question=name, reason=reason, error=server_log.fault(exc))
        raise
    finally:
        if os.getenv("LANGFUSE_PROJECT_ID") and os.getenv("LANGFUSE_SECRET_KEY"):
            threading.Thread(target=_send, args=(record.spans,), daemon=True).start()


def _send(spans):
    try:
        host = (os.getenv("LANGFUSE_HOST") or HOST).rstrip("/")
        if not host.startswith("https://"):
            raise ValueError("LANGFUSE_HOST must start with https://")
        httpx.post(
            host + "/api/public/otel/v1/traces",
            timeout=20,
            headers={
                "Authorization": "Bearer " + os.environ["LANGFUSE_SECRET_KEY"],
                "langfuse-project-id": os.environ["LANGFUSE_PROJECT_ID"],
                "x-langfuse-ingestion-version": "4",
            },
            json={"resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "fitnessbridge"}}]},
                "scopeSpans": [{"scope": {"name": "fitnessbridge"}, "spans": spans}],
            }]},
        ).raise_for_status()
    except Exception as exc:  # a lost log must not matter to the app
        status = getattr(getattr(exc, "response", None), "status_code", "")
        log.warning("AI log not sent: %s %s", type(exc).__name__, status)
