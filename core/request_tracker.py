"""Frontend-independent request scopes shared by inherited asyncio contexts."""

import asyncio
import threading
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RequestContext:
    guild_id: int | None = None
    channel_id: int | None = None
    user_id: int | None = None
    command_name: str = "background"
    request_id: str = field(default_factory=lambda: uuid4().hex)
    started_at_utc: str = field(default_factory=utc_now)
    ended_at_utc: str | None = None
    total_llm_calls: int = 0
    succeeded_calls: int = 0
    failed_calls: int = 0
    retry_calls: int = 0
    tool_loop_calls: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_credits: float = 0.0
    calls_by_route: Counter = field(default_factory=Counter)
    calls_by_model: Counter = field(default_factory=Counter)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _last_call_id: str | None = None
    _active_calls: int = 0
    _children: int = 0
    _scope_closed: bool = False

    def begin_call(self, trace_id: str, route: str, model: str, retry: bool, tool_loop: bool):
        with self._lock:
            if self._scope_closed and not self._children:
                raise RuntimeError("Request scope ended; use spawn_request_task for background work.")
            self.total_llm_calls += 1
            self._active_calls += 1
            self.calls_by_route[route] += 1
            self.calls_by_model[model] += 1
            self.retry_calls += int(retry)
            self.tool_loop_calls += int(tool_loop)
            parent = self._last_call_id if retry or tool_loop else None
            self._last_call_id = trace_id
            return self.total_llm_calls, parent

    def finish_call(self, record: dict) -> None:
        with self._lock:
            self._active_calls -= 1
            self.succeeded_calls += int(record["status"] == "success")
            self.failed_calls += int(record["status"] != "success")
            used, requested = record["model_used"], record["model_requested"]
            if used and used != requested:
                self.calls_by_model[requested] -= 1
                if not self.calls_by_model[requested]:
                    del self.calls_by_model[requested]
                self.calls_by_model[used] += 1
            for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                total = name if name == "total_tokens" else "total_" + name
                setattr(self, total, getattr(self, total) + (record[name] or 0))
            self.total_cost_credits += record["cost_credits"] or 0
            self._maybe_end()

    def _maybe_end(self) -> None:
        if self._scope_closed and not self._active_calls and not self._children:
            self.ended_at_utc = utc_now()

    def close_scope(self) -> None:
        with self._lock:
            self._scope_closed = True
            self._maybe_end()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                name: getattr(self, name)
                for name in (
                    "request_id", "guild_id", "channel_id", "user_id", "command_name",
                    "started_at_utc", "ended_at_utc", "total_llm_calls", "succeeded_calls",
                    "failed_calls", "retry_calls", "tool_loop_calls", "total_prompt_tokens",
                    "total_completion_tokens", "total_tokens", "total_cost_credits",
                )
            } | {
                "calls_by_route_json": dict(self.calls_by_route),
                "calls_by_model_json": dict(self.calls_by_model),
            }


active_request: ContextVar[RequestContext | None] = ContextVar("llm_request", default=None)


@asynccontextmanager
async def request_scope(store, **identifiers):
    context = RequestContext(**identifiers)
    token = active_request.set(context)
    try:
        await store.save_summary(context.snapshot())
        yield context
    finally:
        context.close_scope()
        try:
            await store.save_summary(context.snapshot())
        finally:
            active_request.reset(token)


def spawn_request_task(coroutine, store) -> asyncio.Task:
    """Register detached work before leaving its parent scope; asyncio inherits ContextVars."""
    context = active_request.get()
    if context is None:
        coroutine.close()
        raise RuntimeError("Background request tasks require an active request scope.")
    with context._lock:
        if context._scope_closed:
            coroutine.close()
            raise RuntimeError("Cannot register a task after the request scope ended.")
        context._children += 1

    entered = False

    async def run():
        nonlocal entered
        entered = True
        try:
            return await coroutine
        finally:
            with context._lock:
                context._children -= 1
                context._maybe_end()
            await store.save_summary(context.snapshot())

    task = asyncio.create_task(run())

    def finish_unstarted(completed):
        if entered:
            return
        coroutine.close()
        with context._lock:
            context._children -= 1
            context._maybe_end()
        store.schedule_summary(context)

    task.add_done_callback(finish_unstarted)
    return task
