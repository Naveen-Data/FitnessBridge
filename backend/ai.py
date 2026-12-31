"""The one place that talks to the AI provider (OpenAI's Responses API)."""

import json
import logging
import os
import time
from datetime import UTC, datetime

import httpx
from sqlalchemy import select

import ai_log
import db
import server_log

URL = "https://api.openai.com/v1/responses"
MODEL = "gpt-5.6-luna"
# The user's own cap, well inside OpenAI's free daily allowance. A question under way may finish past it.
DAILY_TOKENS = 200_000
MAX_ROUNDS = 6  # requests per question, so a confused model cannot run up a bill
BUDGET = 40  # seconds for a whole question, inside the app's own wait


class AIError(Exception):
    """Carries a message fit for the app."""


def enabled():
    return bool(os.getenv("COACH_KEY"))


def _used(conn):
    # The allowance starts over at midnight UTC.
    return conn.execute(select(db.logs).where(
        db.logs.c.kind == "ai_usage", db.logs.c.date == datetime.now(UTC).date()
    )).first()


def usage():
    """Tokens this server has used today, as OpenAI counted them."""
    with db.engine.connect() as conn:
        row = _used(conn)
    return {"tokens": row.data["tokens"] if row else 0, "limit": DAILY_TOKENS}


def spent():
    return usage()["tokens"] >= DAILY_TOKENS


def _check_limit():
    if spent():
        raise AIError("Today's AI limit is reached. It starts over at midnight UTC.")


def _count(reply):
    tokens = (reply.get("usage") or {}).get("total_tokens")
    if type(tokens) is not int:
        return
    with db.engine.begin() as conn:
        db.lock(conn)
        row = _used(conn)
        if row:
            conn.execute(db.logs.update().where(db.logs.c.id == row.id).values(data={"tokens": row.data["tokens"] + tokens}))
        else:
            conn.execute(db.logs.insert().values(kind="ai_usage", date=datetime.now(UTC).date(), data={"tokens": tokens}))


def _post(body, timeout, record, on_text=None):
    with record.step("generation", "Model", body, model=os.getenv("COACH_MODEL") or MODEL) as result:
        reply = _request(body, timeout, on_text)
        used = reply.get("usage") or {}
        result["output"] = reply["output"]
        result["usage"] = {
            name: used[key] for name, key in (("input", "input_tokens"), ("output", "output_tokens"), ("total", "total_tokens"))
            if type(used.get(key)) is int
        }
        return reply


def _streamed(url, options, on_text):
    """The same request with the words handed to `on_text` as they are written. Returns the finished reply."""
    options["json"]["stream"] = True
    with httpx.stream("POST", url, **options) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line.startswith("data: {"):
                continue
            event = json.loads(line[6:])
            if event.get("type") == "response.output_text.delta":
                on_text(event["delta"])
            elif event.get("type") in ("response.completed", "response.incomplete", "response.failed"):
                return response.status_code, event["response"]
    raise ValueError("the stream ended early")


def _request(body, timeout, on_text=None):
    url = os.getenv("COACH_URL") or URL
    if not enabled() or not url.startswith("https://"):
        raise AIError("AI is not set up on the server.")
    try:
        with server_log.outside("OpenAI", os.getenv("COACH_MODEL") or MODEL) as facts:
            options = {
                "timeout": timeout,
                "headers": {"Authorization": "Bearer " + os.environ["COACH_KEY"]},
                "json": {
                    "model": os.getenv("COACH_MODEL") or MODEL,
                    "reasoning": {"effort": "low"},
                    "max_output_tokens": 6000,
                    **body,
                },
            }
            if on_text:
                facts["status"], reply = _streamed(url, options, on_text)
            else:
                response = httpx.post(url, **options)
                response.raise_for_status()
                facts["status"], reply = response.status_code, response.json()
            facts["tokens"] = (reply.get("usage") or {}).get("total_tokens")
            facts["answer"] = reply.get("status")
            if not isinstance(reply.get("output"), list):
                raise ValueError
        _count(reply)
        return reply
    except httpx.HTTPStatusError as exc:
        raise AIError({
            401: "The AI key was refused. Check it on the server.",
            429: "The AI limit or credit is used up. Try again later.",
        }.get(exc.response.status_code, "The AI service returned an error. Try again.")) from None
    except (httpx.HTTPError, ValueError, AttributeError):
        raise AIError("The AI service did not answer. Try again.") from None


def _text(reply):
    if reply.get("status") == "incomplete":
        raise AIError("The AI answer was cut short. Try again.")
    text = "".join(
        part.get("text", "")
        for item in reply["output"] if item.get("type") == "message"
        for part in item.get("content") or [] if part.get("type") == "output_text"
    ).strip()
    if not text:
        raise AIError("The AI gave no answer. Try again.")
    return text


def ask(instructions, messages, tools=None, name="Coach question", on_text=None):
    """Answer the last message, letting the model call `tools`: name -> (schema, function)."""
    with ai_log.question(name, messages[-1]["content"]) as (record, result):
        result["output"] = _answer(instructions, messages, tools, record, on_text)
        return result["output"]


def _answer(instructions, messages, tools, record, on_text=None):
    _check_limit()
    items = list(messages)
    declared = [schema for schema, _ in (tools or {}).values()]
    deadline = time.monotonic() + BUDGET
    for turn in range(MAX_ROUNDS):
        body = {"instructions": instructions, "input": items}
        if declared:
            last = turn == MAX_ROUNDS - 1 or deadline - time.monotonic() < 15
            body |= {"tools": declared, "tool_choice": "none" if last else "auto"}
        reply = _post(body, max(5, deadline - time.monotonic()), record, on_text)
        calls = [item for item in reply["output"] if item.get("type") == "function_call"]
        if not calls:
            return _text(reply)
        # Reasoning items have to go back together with the calls they led to.
        items += reply["output"]
        for call in calls:
            with record.step("tool", call.get("name", "?"), call.get("arguments", "")) as step:
                try:
                    result = tools[call["name"]][1](**json.loads(call["arguments"]))
                except (KeyError, TypeError, ValueError) as exc:
                    result = {"error": str(exc)[:200]}
                    server_log.note("AI tool failed", logging.WARNING, tool=call.get("name"), error=server_log.fault(exc))
                step["output"] = result
            items.append({
                "type": "function_call_output", "call_id": call["call_id"],
                "output": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            })
    raise AIError("The AI took too long. Try a simpler question.")


def read(instructions, content, name, schema, title, logged, failed, timeout=40):
    """What the content holds, as an object of the given JSON schema."""
    with ai_log.question(title, logged) as (record, result):
        _check_limit()
        reply = _post({
            "instructions": instructions,
            "input": [{"role": "user", "content": content}],
            "text": {"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
        }, timeout, record)
        try:
            result["output"] = json.loads(_text(reply))
            return result["output"]
        except ValueError:
            raise AIError(failed) from None


def read_images(instructions, images, name, schema):
    return read(
        instructions, [{"type": "input_image", "image_url": image, "detail": "high"} for image in images],
        name, schema, "Label reading", f"{len(images)} photos", "The label could not be read. Try a clearer photo.",
    )
