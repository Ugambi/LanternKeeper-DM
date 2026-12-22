"""Central OpenRouter attempt auditing with off-event-loop, ordered persistence."""

import asyncio
import gzip
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

from openai import APIConnectionError, APIStatusError

from core.audit_redaction import key_fingerprint, redact, register_secret
from core.request_tracker import RequestContext, active_request, request_scope, utc_now


logger = logging.getLogger("lanternkeeper.audit")
CALL_COLUMNS = (
    "trace_id request_id call_index parent_call_id timestamp_utc latency_ms guild_id channel_id "
    "user_id role_or_route model_requested model_used provider generation_id status messages_sha256 "
    "canon_ids_json prompt_tokens completion_tokens reasoning_tokens cached_tokens total_tokens "
    "cost_credits is_byok key_fingerprint error_type"
).split()
SUMMARY_COLUMNS = (
    "request_id guild_id channel_id user_id command_name started_at_utc ended_at_utc total_llm_calls "
    "succeeded_calls failed_calls retry_calls tool_loop_calls calls_by_route_json calls_by_model_json "
    "total_prompt_tokens total_completion_tokens total_tokens total_cost_credits"
).split()
_INTEGER_COLUMNS = {
    "call_index", "guild_id", "channel_id", "user_id", "prompt_tokens", "completion_tokens",
    "reasoning_tokens", "cached_tokens", "total_tokens", "is_byok", "total_llm_calls",
    "succeeded_calls", "failed_calls", "retry_calls", "tool_loop_calls", "total_prompt_tokens",
    "total_completion_tokens",
}
_REAL_COLUMNS = {"cost_credits", "total_cost_credits", "latency_ms"}


@dataclass(frozen=True)
class AuditConfig:
    raw_prompts: bool = False
    blobs: bool = False
    inline_chars: int = 65536
    archive_days: int = 7
    retention_days: int = 90
    retries: int = 2

    def __post_init__(self):
        if self.inline_chars < 256 or self.archive_days < 1 or self.retention_days < self.archive_days or self.retries < 0:
            raise ValueError("Invalid LLM audit size, retention, or retry configuration.")

    @classmethod
    def from_env(cls):
        return cls(
            raw_prompts=os.getenv("LOG_RAW_PROMPTS", "").lower() == "true",
            blobs=os.getenv("LOG_LLM_BLOBS", "").lower() == "true",
            inline_chars=int(os.getenv("LLM_TRACE_INLINE_CHARS", "65536")),
            archive_days=int(os.getenv("LLM_TRACE_ARCHIVE_DAYS", "7")),
            retention_days=int(os.getenv("LLM_TRACE_RETENTION_DAYS", "90")),
            retries=int(os.getenv("OPENROUTER_MAX_RETRIES", "2")),
        )


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def normalize_usage(response) -> dict:
    usage = _field(response, "usage")
    prompt_details = _field(usage, "prompt_tokens_details")
    completion_details = _field(usage, "completion_tokens_details")
    result = {
        "prompt_tokens": _field(usage, "prompt_tokens"),
        "completion_tokens": _field(usage, "completion_tokens"),
        "reasoning_tokens": _field(completion_details, "reasoning_tokens"),
        "cached_tokens": _field(prompt_details, "cached_tokens"),
        "total_tokens": _field(usage, "total_tokens"),
        "cost_credits": _field(usage, "cost"),
    }
    for name, value in result.items():
        valid = (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0
            and (name == "cost_credits" or isinstance(value, int))
        )
        if value is not None and not valid:
            logger.warning("Invalid OpenRouter usage field %s; recorded as unknown", name)
            result[name] = None
    if result["total_tokens"] is None and all(result[name] is not None for name in ("prompt_tokens", "completion_tokens")):
        result["total_tokens"] = result["prompt_tokens"] + result["completion_tokens"]
    return result


class AuditStore:
    def __init__(self, logs_dir: Path, config: AuditConfig | None = None):
        self.logs_dir = logs_dir
        self.config = config or AuditConfig.from_env()
        self.db_path = logs_dir / "telemetry.sqlite"
        self.trace_dir = logs_dir / "llm_traces"
        self._queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._loop = None
        self._initialized = False
        self._summary_tasks: set[asyncio.Task] = set()

    def _initialize(self):
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            for table, columns, primary in (
                ("llm_calls", CALL_COLUMNS, "trace_id"),
                ("request_summaries", SUMMARY_COLUMNS, "request_id"),
            ):
                definitions = [
                    f"{name} {'INTEGER' if name in _INTEGER_COLUMNS else 'REAL' if name in _REAL_COLUMNS else 'TEXT'}"
                    + (" PRIMARY KEY" if name == primary else "")
                    for name in columns
                ]
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({','.join(definitions)})")
            db.execute("CREATE INDEX IF NOT EXISTS calls_request ON llm_calls(request_id)")
            db.execute("CREATE INDEX IF NOT EXISTS calls_timestamp ON llm_calls(timestamp_utc)")
            db.execute("CREATE INDEX IF NOT EXISTS calls_route_model ON llm_calls(role_or_route, model_used)")
            db.execute("CREATE INDEX IF NOT EXISTS summaries_channel ON request_summaries(guild_id, channel_id, started_at_utc)")
        self._retain()
        self._initialized = True

    def _retain(self):
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=self.config.retention_days)).isoformat()
        for path in self.trace_dir.iterdir():
            if not path.is_file() or not (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.gz")):
                continue
            try:
                date = datetime.strptime(path.name[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            age = (now - date).days
            if age >= self.config.retention_days:
                path.unlink()
            elif age >= self.config.archive_days and path.suffix == ".jsonl":
                destination = path.with_suffix(".jsonl.gz")
                if destination.exists():
                    raise FileExistsError(f"Refusing to overwrite audit archive {destination}")
                temporary = destination.with_suffix(".gz.tmp")
                try:
                    with path.open("rb") as source, gzip.open(temporary, "wb") as target:
                        import shutil
                        shutil.copyfileobj(source, target)
                    temporary.replace(destination)
                    path.unlink()
                finally:
                    temporary.unlink(missing_ok=True)
        blob_dir = self.trace_dir / "blobs"
        if blob_dir.exists():
            for path in blob_dir.glob("*.json"):
                if path.is_file() and datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat() < cutoff:
                    path.unlink()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM llm_calls WHERE timestamp_utc < ?", (cutoff,))
            db.execute("DELETE FROM request_summaries WHERE started_at_utc < ?", (cutoff,))
        self._retention_date = now.date()

    def _upsert(self, db, table: str, columns: list[str], record: dict):
        values = [
            _json(record.get(name)) if name.endswith("_json") else record.get(name)
            for name in columns
        ]
        updates = ",".join(f"{name}=excluded.{name}" for name in columns[1:])
        db.execute(
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
            f"ON CONFLICT({columns[0]}) DO UPDATE SET {updates}",
            values,
        )

    def _write(self, record: dict | None, summary: dict | None):
        if not self._initialized:
            self._initialize()
        elif self._retention_date != datetime.now(timezone.utc).date():
            self._retain()
        if record is not None:
            payload = dict(record)
            for name in ("messages", "response", "tools"):
                if name not in payload:
                    continue
                serialized = _json(payload[name])
                if len(serialized) > self.config.inline_chars:
                    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
                    if self.config.blobs:
                        blob_dir = self.trace_dir / "blobs"
                        blob_dir.mkdir(exist_ok=True)
                        blob = blob_dir / f"{record['trace_id']}-{name}-{digest[:16]}.json"
                        if not blob.exists():
                            with blob.open("x", encoding="utf-8") as stream:
                                stream.write(serialized)
                                stream.flush()
                                os.fsync(stream.fileno())
                        payload[name] = {"blob": f"blobs/{blob.name}", "sha256": digest}
                    else:
                        payload[name] = {"omitted": "oversized", "sha256": digest, "chars": len(serialized)}
            path = self.trace_dir / (record["timestamp_utc"][:10] + ".jsonl")
            with path.open("a", encoding="utf-8") as stream:
                stream.write(_json(payload) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        with closing(sqlite3.connect(self.db_path)) as db, db:
            if record is not None:
                self._upsert(db, "llm_calls", CALL_COLUMNS, record)
            if summary is not None:
                self._upsert(db, "request_summaries", SUMMARY_COLUMNS, summary)

    async def _drain(self):
        while not self._queue.empty():
            record, summary, completed = self._queue.get_nowait()
            try:
                await asyncio.to_thread(self._write, record, summary)
            except (OSError, sqlite3.Error, ValueError) as exc:
                logger.error("LLM audit persistence failed (%s)", type(exc).__name__)
                if not completed.done():
                    completed.set_exception(exc)
            else:
                if not completed.done():
                    completed.set_result(None)
            finally:
                self._queue.task_done()

    async def save(self, record: dict | None = None, summary: dict | None = None):
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            if self._worker is not None and not self._worker.done():
                raise RuntimeError("AuditStore cannot write from multiple event loops simultaneously.")
            self._loop, self._queue = loop, asyncio.Queue()
        completed = loop.create_future()
        self._queue.put_nowait((redact(record), redact(summary), completed))
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._drain())
        # A durable started record is a barrier before HTTP submission.
        await asyncio.shield(completed)

    async def save_summary(self, summary: dict):
        await self.save(summary=summary)

    def schedule_summary(self, context: RequestContext):
        async def save_current():
            await self.save_summary(context.snapshot())

        task = asyncio.create_task(save_current())
        self._summary_tasks.add(task)

        def completed(task):
            self._summary_tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                logger.error("Background request summary could not be persisted")

        task.add_done_callback(completed)

    async def start(self):
        await self.save()

    async def close(self):
        if self._summary_tasks:
            await asyncio.gather(*self._summary_tasks)
        if self._worker is not None:
            await asyncio.shield(self._worker)

    def query(self, sql: str, parameters=()) -> list[dict]:
        with closing(sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, parameters)]

    def traces(self, *, request_id: str | None = None, trace_id: str | None = None) -> list[dict]:
        records = {}
        for path in sorted(self.trace_dir.glob("*.jsonl*")):
            if not (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.gz")):
                continue
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        if not line.endswith("\n"):
                            logger.warning("Skipped incomplete trailing audit event in %s", path.name)
                            continue
                        raise
                    if (request_id is None or record["request_id"] == request_id) and (
                        trace_id is None or record["trace_id"] == trace_id
                    ):
                        records[record["trace_id"]] = redact(record)
        return sorted(records.values(), key=lambda record: (record["request_id"], record["call_index"]))


class LLMLogger:
    def __init__(self, store: AuditStore, default_key: str):
        self.store = store
        self.default_key = default_key
        register_secret(default_key)

    async def create(
        self, submit, *args, canon_ids: list[str] | None = None, audit_route: str = "unspecified",
        audit_retry: bool = False, audit_tool_loop: bool = False,
        parent_call_id: str | None = None, **kwargs,
    ):
        if active_request.get() is None:
            async with request_scope(self.store, command_name="background"):
                return await self.create(
                    submit, *args, canon_ids=canon_ids, audit_route=audit_route,
                    audit_retry=audit_retry, audit_tool_loop=audit_tool_loop,
                    parent_call_id=parent_call_id, **kwargs,
                )
        if kwargs.get("stream"):
            kwargs.setdefault("stream_options", {"include_usage": True})
        previous = parent_call_id
        for attempt in range(self.store.config.retries + 1):
            try:
                return await self._attempt(
                    submit, args, kwargs, canon_ids or [], audit_route,
                    audit_retry or attempt > 0, audit_tool_loop, previous,
                )
            except (APIConnectionError, APIStatusError) as exc:
                retryable = isinstance(exc, APIConnectionError) or exc.status_code in (408, 409, 429) or exc.status_code >= 500
                if isinstance(exc, APIStatusError):
                    should_retry = exc.response.headers.get("x-should-retry")
                    if should_retry in ("true", "false"):
                        retryable = should_retry == "true"
                if not retryable or attempt == self.store.config.retries:
                    raise
                logger.warning("Retrying OpenRouter attempt (%s)", type(exc).__name__)
                delay = min(0.5 * 2 ** attempt, 8.0)
                if isinstance(exc, APIStatusError):
                    headers = exc.response.headers
                    retry_after = headers.get("retry-after")
                    try:
                        if headers.get("retry-after-ms"):
                            server_delay = float(headers["retry-after-ms"]) / 1000
                        elif retry_after:
                            try:
                                server_delay = float(retry_after)
                            except ValueError:
                                server_delay = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
                        else:
                            server_delay = 0
                    except (TypeError, ValueError, OverflowError):
                        logger.warning("Invalid OpenRouter retry-after header; using bounded backoff")
                        server_delay = 0
                    if 0 < server_delay <= 60:
                        delay = server_delay
                await asyncio.sleep(delay)

    async def _attempt(self, submit, args, kwargs, canon_ids, route, retry, tool_loop, parent):
        context = active_request.get()
        if context is None:
            raise RuntimeError("LLM attempts require a request context.")
        trace_id = uuid4().hex
        model = kwargs.get("model", "")
        index, inferred_parent = context.begin_call(trace_id, route, model, retry, tool_loop)
        headers = kwargs.get("extra_headers") or {}
        authorization = next((value for key, value in headers.items() if key.casefold() == "authorization"), None)
        key = authorization.removeprefix("Bearer ").strip() if authorization else self.default_key
        register_secret(key)
        messages = kwargs.get("messages") or []
        record = {
            "trace_id": trace_id, "request_id": context.request_id, "call_index": index,
            "parent_call_id": parent or inferred_parent, "timestamp_utc": utc_now(),
            "latency_ms": None, "guild_id": context.guild_id, "channel_id": context.channel_id,
            "user_id": context.user_id, "role_or_route": route, "model_requested": model,
            "model_used": None, "provider": None, "generation_id": None, "status": "started",
            "messages_sha256": hashlib.sha256(_json(messages).encode("utf-8")).hexdigest(),
            "canon_ids_json": list(dict.fromkeys(canon_ids)), **normalize_usage(None),
            "is_byok": bool(authorization), "key_fingerprint": key_fingerprint(key),
            "error_type": None, "retry": retry, "tool_loop": tool_loop,
            "tool_names": [_field(_field(tool, "function"), "name") for tool in kwargs.get("tools") or []],
            "tools_sha256": hashlib.sha256(_json(kwargs.get("tools") or []).encode("utf-8")).hexdigest(),
            "parameters": {name: kwargs[name] for name in (
                "temperature", "max_tokens", "response_format", "tool_choice", "stream", "stream_options"
            ) if name in kwargs},
        }
        if self.store.config.raw_prompts:
            record["messages"] = messages
            record["tools"] = kwargs.get("tools") or []
            record["parameters"]["extra_body"] = kwargs.get("extra_body")
        started = time.monotonic()
        try:
            await self.store.save(record, context.snapshot())
            response = await submit(*args, **kwargs)
        except BaseException as exc:
            await self._finish(record, context, started, error=exc)
            raise
        if kwargs.get("stream"):
            return AuditedStream(response, self, record, context, started)
        await self._finish(record, context, started, response=response)
        return response

    async def _finish(self, record, context, started, response=None, error=None, error_type=None):
        record = dict(record)
        if _field(response, "error"):
            error_type = error_type or "OpenRouterResponseError"
        record.update(normalize_usage(response))
        record.update(
            latency_ms=round((time.monotonic() - started) * 1000, 3),
            model_used=_field(response, "model"), provider=_field(response, "provider"),
            generation_id=_field(response, "id"),
            status="error" if error is not None or error_type else "success",
            error_type=type(error).__name__ if error is not None else error_type,
        )
        choices = _field(response, "choices") or []
        record["response_metadata"] = {
            "finish_reasons": [_field(choice, "finish_reason") for choice in choices],
            "tool_names": [
                _field(_field(call, "function"), "name")
                for choice in choices for call in _field(_field(choice, "message"), "tool_calls") or []
            ],
        }
        if response is not None and self.store.config.raw_prompts:
            if hasattr(response, "model_dump"):
                record["response"] = response.model_dump(mode="json")
            elif isinstance(response, dict):
                record["response"] = response
            else:
                record["response"] = {"model": _field(response, "model"), "usage": normalize_usage(response)}
        context.finish_call(record)
        await self.store.save(record, context.snapshot())


class AuditedStream:
    def __init__(self, stream, audit, record, context, started):
        self.stream, self.audit, self.record = stream, audit, record
        self.context, self.started = context, started
        self.response = {}
        self.finished = False
        self.saw_finish = False
        self.chunks = []

    def __aiter__(self):
        return self._iterate()

    async def _finalize(self, error=None, error_type=None):
        if self.finished:
            return
        self.finished = True
        response = dict(self.response)
        if self.audit.store.config.raw_prompts:
            response["chunks"] = self.chunks
        await self.audit._finish(
            self.record, self.context, self.started, response=response, error=error, error_type=error_type,
        )

    async def _iterate(self):
        try:
            async for chunk in self.stream:
                for name in ("id", "model", "provider", "usage"):
                    value = _field(chunk, name)
                    if value is not None:
                        self.response[name] = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
                self.saw_finish |= any(_field(choice, "finish_reason") is not None for choice in _field(chunk, "choices", []))
                if self.audit.store.config.raw_prompts:
                    self.chunks.append(redact(chunk.model_dump(mode="json") if hasattr(chunk, "model_dump") else chunk))
                yield chunk
        except BaseException as exc:
            await self._finalize(error=exc)
            raise
        else:
            await self._finalize(error_type=(
                "IncompleteStream" if not self.saw_finish else "MissingUsage" if not self.response.get("usage") else None
            ))
        finally:
            if not self.finished:
                await self._finalize(error_type="AbortedStream")

    async def close(self):
        try:
            await self.stream.close()
        finally:
            await self._finalize(error_type="AbortedStream")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            await self.stream.close()
        finally:
            await self._finalize(error=exc, error_type="AbortedStream" if not self.finished else None)
