import hashlib
import itertools
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

from openai import DefaultAsyncHttpxClient
from core.audit_redaction import RedactingFormatter, redact_text

model_io_logger = logging.getLogger("lanternkeeper.model_io")
model_io_logger.propagate = False
_counter = itertools.count(1)
_MAX_FIELD_CHARS = int(os.getenv("MODEL_IO_MAX_CHARS", "6000"))
_RECORD_HEADER = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} (?=(?:REQUEST|RESPONSE) #)"
)
_CALL_ID = re.compile(r"^((?:REQUEST|RESPONSE) )#\S+")


def _records(path: Path) -> Iterator[str]:
    with path.open(encoding="utf-8", newline="") as stream:
        lines: list[str] = []
        for line in stream:
            if _RECORD_HEADER.match(line) and lines:
                yield "".join(lines)
                lines = []
            lines.append(line)
        if lines:
            yield "".join(lines)


def _fingerprint(text: str) -> bytes:
    text = _RECORD_HEADER.sub("", text, count=1)
    text = _CALL_ID.sub(r"\1", text, count=1)
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).digest()


def deduplicate_log(path: Path) -> int:
    """Remove repeated complete records offline, retaining their first occurrence."""
    original = path.stat()
    seen: set[bytes] = set()
    removed = 0
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            for record in _records(path):
                key = _fingerprint(record)
                if key in seen:
                    removed += 1
                else:
                    stream.write(record)
                    seen.add(key)
        except BaseException:
            stream.close()
            temporary.unlink()
            raise
    try:
        current = path.stat()
        if (current.st_size, current.st_mtime_ns) != (original.st_size, original.st_mtime_ns):
            raise RuntimeError("Model log changed during cleanup; stop its writer and retry.")
        if removed:
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return removed


class _UniqueRotatingFileHandler(RotatingFileHandler):
    def __init__(self, path: Path) -> None:
        self._seen: set[bytes] = set()
        for existing in (path, *(path.with_name(f"{path.name}.{i}") for i in range(1, 4))):
            if existing.exists():
                self._seen.update(_fingerprint(record) for record in _records(existing))
        super().__init__(path, maxBytes=20 * 1024 * 1024, backupCount=3, encoding="utf-8")

    def emit(self, record: logging.LogRecord) -> None:
        # Handler.handle holds its lock across the duplicate check and write.
        key = _fingerprint(record.getMessage() + self.terminator)
        if key in self._seen:
            return
        try:
            if self.shouldRollover(record):
                self.doRollover()
            if self.stream is None:
                self.stream = self._open()
            self.stream.write(self.format(record) + self.terminator)
            self.flush()
        except (OSError, ValueError):
            self.handleError(record)
        else:
            self._seen.add(key)


def _clip(text: str) -> str:
    if len(text) <= _MAX_FIELD_CHARS:
        return text
    return f"{text[:_MAX_FIELD_CHARS]}... [clipped {len(text) - _MAX_FIELD_CHARS} chars]"


def _format_request(body: dict) -> str:
    if os.getenv("LOG_RAW_PROMPTS", "").lower() != "true":
        messages = json.dumps(body.get("messages") or [], sort_keys=True, ensure_ascii=False)
        return f"model={body.get('model')} messages_sha256={hashlib.sha256(messages.encode('utf-8')).hexdigest()}"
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
    if os.getenv("LOG_RAW_PROMPTS", "").lower() != "true":
        return f"status={status} response_sha256={hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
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
    model_io_logger.info("REQUEST #%s %s\n%s", request.extensions["lk_call_id"], request.method, redact_text(text))


async def _log_response(response) -> None:
    await response.aread()
    call_id = response.request.extensions.get("lk_call_id")
    try:
        text = _format_response(response.status_code, response.text)
    except Exception:  # logging must never break a model call
        text = "<unreadable response body>"
    model_io_logger.info("RESPONSE #%s\n%s", call_id, redact_text(text))


def build_http_client(logs_dir: Path) -> DefaultAsyncHttpxClient | None:
    """Deprecated compatibility logger; the bot uses core.llm_logger instead."""
    if os.getenv("LOG_MODEL_IO", "false").lower() != "true":
        return None
    path = (logs_dir / "model_io.log").resolve()
    if not any(
        isinstance(handler, _UniqueRotatingFileHandler) and handler.baseFilename == str(path)
        for handler in model_io_logger.handlers
    ):
        handler = _UniqueRotatingFileHandler(path)
        handler.setFormatter(RedactingFormatter("%(asctime)s %(message)s"))
        model_io_logger.addHandler(handler)
    model_io_logger.setLevel(logging.INFO)
    return DefaultAsyncHttpxClient(
        event_hooks={"request": [_log_request], "response": [_log_response]}
    )
