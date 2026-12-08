import itertools
import json
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from openai import DefaultAsyncHttpxClient

model_io_logger = logging.getLogger("lanternkeeper.model_io")
model_io_logger.propagate = False
_counter = itertools.count(1)
_MAX_FIELD_CHARS = int(os.getenv("MODEL_IO_MAX_CHARS", "6000"))


def _clip(text: str) -> str:
    if len(text) <= _MAX_FIELD_CHARS:
        return text
    return f"{text[:_MAX_FIELD_CHARS]}... [clipped {len(text) - _MAX_FIELD_CHARS} chars]"


def _format_request(body: dict) -> str:
    lines = [
        f"model={body.get('model')} temperature={body.get('temperature')} "
        f"max_tokens={body.get('max_tokens')} tool_choice={body.get('tool_choice')} "
        f"response_format={body.get('response_format')}"
    ]
    tools = [tool.get("function", {}).get("name") for tool in body.get("tools") or []]
    if tools:
        lines.append(f"tools={tools}")
    for message in body.get("messages", []):
        content = message.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        lines.append(f"--- {message.get('role')} ---\n{_clip(content)}")
        if message.get("tool_calls"):
            lines.append(_clip(json.dumps(message["tool_calls"], ensure_ascii=False)))
    return "\n".join(lines)


def _format_response(status: int, raw: str) -> str:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return f"status={status} NON-JSON BODY:\n{_clip(raw)}"
    lines = [f"status={status} model={data.get('model')} usage={data.get('usage')}"]
    if "error" in data:
        lines.append(f"error={_clip(json.dumps(data['error'], ensure_ascii=False))}")
    for choice in data.get("choices") or []:
        message = choice.get("message") or {}
        lines.append(f"finish_reason={choice.get('finish_reason')}")
        lines.append(f"content:\n{_clip(message.get('content') or '')}")
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            lines.append(f"tool_call {function.get('name')}: {_clip(str(function.get('arguments')))}")
    return "\n".join(lines)


async def _log_request(request) -> None:
    request.extensions["lk_call_id"] = next(_counter)
    try:
        text = _format_request(json.loads(request.content or b"{}"))
    except Exception:  # logging must never break a model call
        text = "<unreadable request body>"
    model_io_logger.info("REQUEST #%s %s %s\n%s", request.extensions["lk_call_id"], request.method, request.url, text)


async def _log_response(response) -> None:
    await response.aread()
    call_id = response.request.extensions.get("lk_call_id")
    try:
        text = _format_response(response.status_code, response.text)
    except Exception:  # logging must never break a model call
        text = "<unreadable response body>"
    model_io_logger.info("RESPONSE #%s\n%s", call_id, text)


def build_http_client(logs_dir: Path) -> DefaultAsyncHttpxClient | None:
    """Create an HTTP client that logs every model request and response to logs/model_io.log."""
    if os.getenv("LOG_MODEL_IO", "true").lower() != "true":
        return None
    handler = RotatingFileHandler(
        logs_dir / "model_io.log", maxBytes=20 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    model_io_logger.setLevel(logging.INFO)
    model_io_logger.addHandler(handler)
    return DefaultAsyncHttpxClient(
        event_hooks={"request": [_log_request], "response": [_log_response]}
    )
