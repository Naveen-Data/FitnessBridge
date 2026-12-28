"""The one place that talks to the AI provider (OpenAI's Responses API)."""

import json
import os
import time

import httpx

URL = "https://api.openai.com/v1/responses"
MODEL = "gpt-5.6-luna"
MAX_ROUNDS = 6  # requests per question, so a confused model cannot run up a bill
BUDGET = 40  # seconds for a whole question, inside the app's own wait


class AIError(Exception):
    """Carries a message fit for the app."""


def enabled():
    return bool(os.getenv("COACH_KEY"))


def _post(body, timeout):
    url = os.getenv("COACH_URL") or URL
    if not enabled() or not url.startswith("https://"):
        raise AIError("AI is not set up on the server.")
    try:
        response = httpx.post(
            url,
            timeout=timeout,
            headers={"Authorization": "Bearer " + os.environ["COACH_KEY"]},
            json={
                "model": os.getenv("COACH_MODEL") or MODEL,
                "reasoning": {"effort": "low"},
                "max_output_tokens": 6000,
                **body,
            },
        )
        response.raise_for_status()
        reply = response.json()
        if not isinstance(reply.get("output"), list):
            raise ValueError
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


def ask(instructions, messages, tools=None):
    """Answer the last message, letting the model call `tools`: name -> (schema, function)."""
    items = list(messages)
    declared = [schema for schema, _ in (tools or {}).values()]
    deadline = time.monotonic() + BUDGET
    for turn in range(MAX_ROUNDS):
        body = {"instructions": instructions, "input": items}
        if declared:
            last = turn == MAX_ROUNDS - 1 or deadline - time.monotonic() < 15
            body |= {"tools": declared, "tool_choice": "none" if last else "auto"}
        reply = _post(body, max(5, deadline - time.monotonic()))
        calls = [item for item in reply["output"] if item.get("type") == "function_call"]
        if not calls:
            return _text(reply)
        # Reasoning items have to go back together with the calls they led to.
        items += reply["output"]
        for call in calls:
            try:
                result = tools[call["name"]][1](**json.loads(call["arguments"]))
            except (KeyError, TypeError, ValueError) as exc:
                result = {"error": str(exc)[:200]}
            items.append({
                "type": "function_call_output", "call_id": call["call_id"],
                "output": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            })
    raise AIError("The AI took too long. Try a simpler question.")


def read_images(instructions, images, name, schema):
    """What the pictures show, as an object of the given JSON schema."""
    reply = _post({
        "instructions": instructions,
        "input": [{"role": "user", "content": [
            {"type": "input_image", "image_url": image, "detail": "high"} for image in images
        ]}],
        "text": {"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
    }, 40)
    try:
        return json.loads(_text(reply))
    except ValueError:
        raise AIError("The label could not be read. Try a clearer photo.") from None
