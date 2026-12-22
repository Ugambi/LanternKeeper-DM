import asyncio
import hashlib
import json
import logging
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import APIStatusError

from core.audit_redaction import RedactingFormatter
from core.llm_logger import AuditConfig, AuditStore, LLMLogger
from core.request_tracker import active_request, request_scope, spawn_request_task


def response():
    return {
        "id": "gen-test", "model": "provider/used", "provider": "test-provider",
        "usage": {
            "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.02,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
        "choices": [{"message": {"content": "The door opens."}}],
    }


class Stream:
    def __init__(self, chunks, error=None):
        self.chunks, self.error = chunks, error

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.error:
            raise self.error

    async def close(self):
        pass


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = AuditStore(self.root, AuditConfig(raw_prompts=True, retries=1))
        self.audit = LLMLogger(self.store, "opaque-default-test-secret")
        self.addAsyncCleanup(self.store.close)

    async def call(self, submit, **kwargs):
        return await self.audit.create(
            submit, model="provider/requested",
            messages=[{"role": "user", "content": "Open the door."}],
            audit_route="tavern_chat", **kwargs,
        )

    def summaries(self):
        return self.store.query("SELECT * FROM request_summaries")

    async def test_retry_and_tool_loop_attempts_have_durable_starts_and_one_indexed_row_each(self):
        error = APIStatusError(
            "rate limited", response=httpx.Response(429, request=httpx.Request("POST", "https://test.invalid")),
            body=None,
        )
        submitted = []

        async def submit(**kwargs):
            records = [json.loads(line) for path in self.store.trace_dir.glob("*.jsonl") for line in path.read_text().splitlines()]
            self.assertEqual(records[-1]["status"], "started")
            submitted.append(kwargs)
            if len(submitted) == 1:
                raise error
            return response()

        async with request_scope(self.store, guild_id=11, channel_id=22, user_id=33, command_name="story") as context:
            with patch("core.llm_logger.asyncio.sleep", new=AsyncMock()):
                await self.call(submit, canon_ids=["BaseCanon/lore/myths.md"])
            await self.call(submit, audit_tool_loop=True)
            await self.call(submit, audit_retry=True, audit_tool_loop=True)
        summary = self.summaries()[0]
        self.assertEqual(
            [summary[name] for name in ("total_llm_calls", "succeeded_calls", "failed_calls", "retry_calls", "tool_loop_calls")],
            [4, 3, 1, 2, 2],
        )
        self.assertEqual(json.loads(summary["calls_by_route_json"]), {"tavern_chat": 4})
        self.assertEqual(summary["total_tokens"], 45)
        self.assertAlmostEqual(summary["total_cost_credits"], 0.06)
        calls = self.store.query("SELECT * FROM llm_calls ORDER BY call_index")
        self.assertEqual([call["call_index"] for call in calls], [1, 2, 3, 4])
        self.assertEqual(calls[1]["parent_call_id"], calls[0]["trace_id"])
        self.assertEqual(calls[2]["parent_call_id"], calls[1]["trace_id"])
        self.assertEqual(calls[1]["reasoning_tokens"], 2)
        self.assertEqual(calls[1]["cached_tokens"], 3)
        self.assertEqual(calls[1]["generation_id"], "gen-test")
        self.assertEqual(json.loads(calls[0]["canon_ids_json"]), ["BaseCanon/lore/myths.md"])
        self.assertEqual(len(self.store.traces(request_id=context.request_id)), 4)
        self.assertIsNone(active_request.get())

    async def test_concurrent_requests_and_child_calls_do_not_cross_contaminate(self):
        ready = asyncio.Event()
        entered = 0

        async def submit(**kwargs):
            nonlocal entered
            entered += 1
            if entered >= 2:
                ready.set()
            await ready.wait()
            return response()

        async def turn(user, count):
            async with request_scope(self.store, user_id=user, command_name="story"):
                await self.call(submit)
                for _ in range(count - 1):
                    await self.call(AsyncMock(return_value=response()), audit_tool_loop=True)

        await asyncio.gather(turn(1, 3), turn(2, 2))
        summaries = sorted(self.summaries(), key=lambda row: row["user_id"])
        self.assertEqual([row["total_llm_calls"] for row in summaries], [3, 2])
        for summary in summaries:
            calls = self.store.query(
                "SELECT call_index,user_id FROM llm_calls WHERE request_id=? ORDER BY call_index", (summary["request_id"],),
            )
            self.assertEqual([call["call_index"] for call in calls], list(range(1, summary["total_llm_calls"] + 1)))
            self.assertTrue(all(call["user_id"] == summary["user_id"] for call in calls))

    async def test_registered_background_work_updates_parent_after_handler_returns(self):
        release = asyncio.Event()

        async def child():
            await release.wait()
            await self.call(AsyncMock(return_value=response()))

        async with request_scope(self.store, user_id=7) as context:
            task = spawn_request_task(child(), self.store)
        self.assertIsNone(active_request.get())
        self.assertIsNone(self.summaries()[0]["ended_at_utc"])
        release.set()
        await task
        self.assertEqual(self.summaries()[0]["total_llm_calls"], 1)
        self.assertIsNotNone(self.summaries()[0]["ended_at_utc"])
        self.assertEqual(self.store.traces()[0]["request_id"], context.request_id)

    async def test_cancelled_unstarted_child_does_not_leave_parent_open(self):
        async with request_scope(self.store):
            task = spawn_request_task(self.call(AsyncMock(return_value=response())), self.store)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await self.store.close()
        self.assertEqual(self.summaries()[0]["total_llm_calls"], 0)
        self.assertIsNotNone(self.summaries()[0]["ended_at_utc"])

    async def test_failed_call_without_usage_and_cancelled_call_are_counted(self):
        async with request_scope(self.store):
            with self.assertRaises(TimeoutError):
                await self.call(AsyncMock(side_effect=TimeoutError("No usage")))
            entered = asyncio.Event()

            async def hang(**kwargs):
                entered.set()
                await asyncio.Event().wait()

            task = asyncio.create_task(self.call(hang))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        calls = self.store.traces()
        self.assertEqual([call["status"] for call in calls], ["error", "error"])
        self.assertTrue(all(call["prompt_tokens"] is None and call["cost_credits"] is None for call in calls))
        self.assertEqual(self.summaries()[0]["failed_calls"], 2)
        self.assertEqual(calls[1]["error_type"], "CancelledError")

    async def test_stream_usage_completion_failure_and_early_close(self):
        async with request_scope(self.store):
            good = Stream([
                {"id": "gen-stream", "model": "provider/stream", "choices": [{"finish_reason": "stop"}]},
                {"choices": [], "usage": response()["usage"]},
            ])
            async with await self.call(AsyncMock(return_value=good), stream=True) as stream:
                self.assertEqual(len([chunk async for chunk in stream]), 2)
            missing = Stream([{"choices": [{"finish_reason": "stop"}]}])
            async with await self.call(AsyncMock(return_value=missing), stream=True) as stream:
                _ = [chunk async for chunk in stream]
            failed = Stream([], TimeoutError())
            async with await self.call(AsyncMock(return_value=failed), stream=True) as stream:
                with self.assertRaises(TimeoutError):
                    _ = [chunk async for chunk in stream]
            async with await self.call(AsyncMock(return_value=Stream([])), stream=True):
                pass
        calls = self.store.traces()
        self.assertEqual([call["status"] for call in calls], ["success", "error", "error", "error"])
        self.assertEqual([call["error_type"] for call in calls], [None, "MissingUsage", "TimeoutError", "AbortedStream"])
        self.assertEqual(calls[0]["generation_id"], "gen-stream")
        self.assertEqual(calls[0]["total_tokens"], 15)
        self.assertEqual(self.summaries()[0]["failed_calls"], 3)

    async def test_raw_payload_gating_and_redaction_cover_jsonl_sqlite_and_app_log(self):
        key = "sk-or-v1-byok-test-123456789"
        unknown_key = "sk-or-v1-never-registered-987"
        messages = [{"role": "user", "content": f"Key {key}, other {unknown_key}, opaque-default-test-secret\nAuthorization: Bearer secret-header"}]
        submitted = AsyncMock(return_value={**response(), "secret": key, "Authorization": "never-write-header"})
        async with request_scope(self.store):
            await self.audit.create(
                submitted, model="test/model", messages=messages, extra_headers={"Authorization": f"Bearer {key}"},
                audit_route="dm_direct", tools=[{"function": {"name": "secret", "description": key}}],
            )
        self.assertEqual(submitted.await_args.kwargs["messages"], messages)
        trace = self.store.traces()[0]
        self.assertEqual(trace["messages_sha256"], hashlib.sha256(
            json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest())
        self.assertEqual(trace["key_fingerprint"], hashlib.sha256(key.encode()).hexdigest()[:16])
        self.assertTrue(trace["is_byok"])
        handler = logging.FileHandler(self.root / "app.log", encoding="utf-8")
        handler.setFormatter(RedactingFormatter("%(message)s"))
        operational = logging.Logger("test-operational")
        operational.addHandler(handler)
        try:
            try:
                raise ValueError(f"{key} opaque-default-test-secret Authorization: Bearer secret-header")
            except ValueError:
                operational.exception("Failed call %s", unknown_key)
        finally:
            handler.close()
        with closing(sqlite3.connect(self.store.db_path)) as db:
            dump = "\n".join(db.iterdump())
        text = dump + "\n".join(path.read_text() for path in self.root.rglob("*") if path.suffix in (".jsonl", ".log"))
        for secret in (key, unknown_key, "opaque-default-test-secret", "secret-header", "never-write-header"):
            self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", text)
        disabled = AuditStore(self.root / "disabled", AuditConfig(raw_prompts=False, retries=0))
        await LLMLogger(disabled, "opaque-disabled-key").create(
            AsyncMock(return_value=response()), model="test", messages=[{"role": "user", "content": "private backstory"}],
        )
        self.assertNotIn("private backstory", next(disabled.trace_dir.glob("*.jsonl")).read_text())
        self.assertNotIn("messages", disabled.traces()[0])
        await disabled.close()

    async def test_redacted_overflow_blobs_and_archived_trace_lookup(self):
        store = AuditStore(self.root / "blobs-test", AuditConfig(raw_prompts=True, blobs=True, inline_chars=256, retries=0))
        audit = LLMLogger(store, "test-key")
        await audit.create(
            AsyncMock(return_value=response()), model="test",
            messages=[{"role": "user", "content": "x" * 1000 + "sk-or-v1-hidden"}],
        )
        trace = store.traces()[0]
        blob = store.trace_dir / trace["messages"]["blob"]
        self.assertNotIn("sk-or-v1-hidden", blob.read_text())
        old = (datetime.now(timezone.utc) - timedelta(days=8)).date().isoformat()
        current = next(store.trace_dir.glob("*.jsonl"))
        current.rename(store.trace_dir / f"{old}.jsonl")
        await asyncio.to_thread(store._retain)
        self.assertTrue((store.trace_dir / f"{old}.jsonl.gz").exists())
        self.assertEqual(store.traces(trace_id=trace["trace_id"])[0]["trace_id"], trace["trace_id"])
        await store.close()

    async def test_persistence_failure_prevents_http_submission(self):
        submit = AsyncMock()
        original = self.store._write

        def fail_start(record, summary):
            if record and record["status"] == "started":
                raise OSError("disk full")
            return original(record, summary)

        with patch.object(self.store, "_write", side_effect=fail_start), self.assertLogs("lanternkeeper.audit", level="ERROR"):
            with self.assertRaises(OSError):
                await self.call(submit)
        submit.assert_not_awaited()
        self.assertIsNone(active_request.get())

    async def test_writer_runs_off_event_loop(self):
        import threading
        writer_threads = []
        original = self.store._write

        def write(record, summary):
            writer_threads.append(threading.get_ident())
            return original(record, summary)

        with patch.object(self.store, "_write", side_effect=write):
            await self.call(AsyncMock(return_value=response()))
        self.assertTrue(writer_threads)
        self.assertNotIn(threading.get_ident(), writer_threads)

    async def test_retry_respects_provider_backoff_and_no_retry_header(self):
        error = APIStatusError(
            "slow down", response=httpx.Response(
                429, headers={"retry-after": "3"},
                request=httpx.Request("POST", "https://test.invalid"),
            ), body=None,
        )
        with patch("core.llm_logger.asyncio.sleep", new=AsyncMock()) as sleep:
            await self.call(AsyncMock(side_effect=[error, response()]))
        sleep.assert_awaited_once_with(3.0)
        error.response.headers["x-should-retry"] = "false"
        submit = AsyncMock(side_effect=error)
        with self.assertRaises(APIStatusError):
            await self.call(submit)
        self.assertEqual(submit.await_count, 1)

    async def test_lookup_preserves_complete_events_before_crash_truncated_tail(self):
        await self.call(AsyncMock(return_value=response()))
        path = next(self.store.trace_dir.glob("*.jsonl"))
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"trace_id":')
        with self.assertLogs("lanternkeeper.audit", level="WARNING"):
            records = self.store.traces()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "success")

    async def test_cli_reads_call_sequence_totals_and_top_without_bot_import(self):
        from scripts.inspect_telemetry import main
        import contextlib
        import io
        await self.call(AsyncMock(return_value=response()))
        trace = self.store.traces()[0]
        for arguments in (
            ["top"], ["totals", "--by", "all"], ["lookup", "--request-id", trace["request_id"]],
            ["lookup", "--trace-id", trace["trace_id"]],
        ):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = main(["--logs-dir", str(self.root), *arguments])
            self.assertEqual(result, 0)
            self.assertEqual(len(json.loads(output.getvalue())), 1)
