import asyncio
import base64
import copy
import os
import json
import logging
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.update(
    DISCORD_BOT_TOKEN="test-token",
    OPENROUTER_API_KEY="test-key",
    DISCORD_CHANNEL_ID="123",
)

import main
from src.discord_frontend import bot_context as app
from core import base_canon, campaign_images, gamestate, message_utils, starter_kits
from core.campaign_data import prepare_campaign
from core.review_content import add_entry, list_entries, review_entry
from src.discord_frontend import campaign_tracking
from src.discord_frontend import character_management as characters
from src.discord_frontend import message_handlers as handlers
from src.discord_frontend import model_io_log, ooc_management, review_management
from src.discord_frontend import story_management as story
from core.character_options import XP_THRESHOLDS


real_extract_starting_equipment = characters.extract_starting_equipment
real_generate_scene_selection = campaign_tracking.generate_scene_selection
real_ensure_active_scene = campaign_tracking.ensure_active_scene


def model_response(narrative, check_ability=None):
    content = json.dumps({"narrative": narrative, "check_ability": check_ability})
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def ooc_response(reply, action=None):
    content = json.dumps({"reply": reply, "action": action})
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")])


def character_sheet():
    return {
        "name": "Borin", "class": "fighter", "scores": [14, 12, 14, 10, 10, 10],
        "description": "Broad-shouldered", "race": "Dwarf", "background": "Guard",
        "inventory": ["Axe", "Shield"], "health": 70, "gold": 20,
    }


def tool_response(*calls):
    tool_calls = [
        SimpleNamespace(id=f"call-{index}", type="function", function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments),
        ))
        for index, (name, arguments) in enumerate(calls)
    ]
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=tool_calls), finish_reason="tool_calls",
    )])


def make_message(channel_id=123, content="I open the door.", bot=False, gm=False, user_id=1):
    channel = MagicMock()
    channel.id = channel_id
    channel.send = AsyncMock()
    message = SimpleNamespace(
        author=SimpleNamespace(
            id=user_id, bot=bot, display_name="Adventurer",
            guild_permissions=SimpleNamespace(manage_guild=gm),
        ),
        channel=channel,
        content=content,
        guild=SimpleNamespace(filesize_limit=10 * 1024 * 1024),
        reply=AsyncMock(),
    )
    return message


class ModelIOLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_client_setup_and_hooks_store_unique_records(self):
        import httpx

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model_io.log"
            original_handlers = model_io_log.model_io_logger.handlers[:]
            model_io_log.model_io_logger.handlers = []
            clients = []
            try:
                with patch.dict(os.environ, {"LOG_MODEL_IO": "true"}):
                    clients = [model_io_log.build_http_client(Path(directory)) for _ in range(2)]
                handlers = [
                    handler for handler in model_io_log.model_io_logger.handlers
                    if handler not in original_handlers
                ]
                self.assertEqual(len(handlers), 1)
                for content in ("Same", "Same", "Changed", "Same\n"):
                    request = httpx.Request("POST", "https://example.test", json={
                        "messages": [{"role": "user", "content": content}],
                    })
                    await model_io_log._log_request(request)
                    response = httpx.Response(200, request=request, json={
                        "choices": [{"message": {"content": "Answer"}}],
                    })
                    await model_io_log._log_response(response)
                records = list(model_io_log._records(path))
                self.assertEqual(len(records), 4)
                self.assertEqual(sum("REQUEST #" in record for record in records), 3)
                self.assertEqual(sum("RESPONSE #" in record for record in records), 1)
            finally:
                for client in clients:
                    await client.aclose()
                for handler in model_io_log.model_io_logger.handlers[:]:
                    if handler not in original_handlers:
                        model_io_log.model_io_logger.removeHandler(handler)
                        handler.close()
                model_io_log.model_io_logger.handlers = original_handlers

    def test_duplicates_are_checked_after_restart_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model_io.log"
            path.with_name("model_io.log.1").write_text(
                "2026-12-01 01:02:03,000 REQUEST #1 POST https://example.test\nold\n",
                encoding="utf-8",
            )
            path.write_text(
                "2026-12-02 01:02:03,000 RESPONSE #1\nanswer\n", encoding="utf-8",
            )
            handler = model_io_log._UniqueRotatingFileHandler(path)
            handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
            logger = logging.Logger("test-model-io")
            logger.addHandler(handler)
            try:
                logger.warning("REQUEST #99 POST https://example.test\nold")
                logger.warning("RESPONSE #99\nanswer")
                self.assertEqual(len(list(model_io_log._records(path))), 1)
                handler.maxBytes = 1
                logger.warning("REQUEST #100 POST https://example.test\nnew")
                handler.maxBytes = 0
                logger.warning("REQUEST #101 POST https://example.test\nnew")
                self.assertEqual(len(list(model_io_log._records(path))), 1)
                self.assertIn("new", path.read_text(encoding="utf-8"))
            finally:
                handler.close()

    def test_cleanup_preserves_first_record_and_changed_payloads(self):
        first = "2026-12-01 01:02:03,000 REQUEST #1 POST https://example.test\r\nsame\r\n"
        changed = "2026-12-01 01:02:04,000 REQUEST #2 POST https://example.test\r\nchanged\r\n"
        duplicate = "2026-12-02 01:02:03,000 REQUEST #20 POST https://example.test\r\nsame\r\n"
        response = "2026-12-02 01:02:04,000 RESPONSE #20\r\nsame\r\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model_io.log"
            path.write_bytes((first + changed + duplicate + response).encode("utf-8"))
            self.assertEqual(model_io_log.deduplicate_log(path), 1)
            self.assertEqual(path.read_bytes(), (first + changed + response).encode("utf-8"))
            self.assertEqual(model_io_log.deduplicate_log(path), 0)


class LanternKeeperTests(unittest.IsolatedAsyncioTestCase):
    def test_base_canon_selects_matching_names_and_refreshes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "overview.md").write_text("The north is cold.", encoding="utf-8")
            (root / "characters").mkdir()
            aria = root / "characters" / "Aria.md"
            aria.write_text("Aria knows the mayor.", encoding="utf-8")
            (root / "characters" / "Borin.md").write_text("Borin's secret.", encoding="utf-8")
            messages = base_canon.load_canon(root, "Explore", ["Aria"], "test/acting")
            content = json.dumps(messages)
            self.assertIn("The north is cold.", content)
            self.assertIn("characters/Aria.md", content)
            self.assertNotIn("Borin", content)
            aria.write_text("Aria found a map.", encoding="utf-8")
            self.assertIn("Aria found a map.", json.dumps(base_canon.load_canon(root, "", ["Aria"], "test/acting")))
            (root / "Ashford_map.md").write_text("The village has a bridge.", encoding="utf-8")
            matched = base_canon.load_canon(root, "I inspect the Ashford-map.", [], "test/acting")
            self.assertIn("The village has a bridge.", json.dumps(matched))

    def test_base_canon_limits_text_and_reports_invalid_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            overview = root / "overview.md"
            overview.write_text("x" * 20000, encoding="utf-8")
            with self.assertLogs("lanternkeeper", level="WARNING"):
                messages = base_canon.load_canon(root, "", [], "test/acting")
            parts = messages[1]["content"]
            self.assertEqual(sum(len(part["text"]) for part in parts), base_canon.MAX_CANON_CHARS)
            overview.write_bytes(b"\xff")
            with self.assertRaises(base_canon.CanonError):
                base_canon.load_canon(root, "", [], "test/acting")
            overview.write_bytes(b"x" * (base_canon.MAX_FILE_BYTES + 1))
            with self.assertRaises(base_canon.CanonError):
                base_canon.load_canon(root, "", [], "test/acting")

    async def test_campaign_metadata_reaches_all_model_requests_and_fails_closed(self):
        from openai import OpenAIError

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            metadata = paths.base_canon / "campaign.yaml"
            metadata.write_text("tone: hopeful\nsafety:\n  lines: [cruelty]\n", encoding="utf-8")
            sent = AsyncMock(return_value=SimpleNamespace())
            with patch.object(app, "BASECANON_DIR", paths.base_canon), patch.object(app, "_create_request", sent):
                await app._create_with_role_rules(model="test/model", messages=[{"role": "user", "content": "Hello"}])
                self.assertIn("hopeful", str(sent.await_args.kwargs["messages"]))
                self.assertIn("cruelty", str(sent.await_args.kwargs["messages"]))
                canon = base_canon.load_canon(paths.base_canon, "", [], "test/model")
                await app._create_with_role_rules(model="test/model", messages=canon)
                self.assertEqual(str(sent.await_args.kwargs["messages"]).count("[BaseCanon: campaign.yaml]"), 1)
                await app._create_with_role_rules(model=app.IMAGE_MODEL, messages=[{"role": "user", "content": "A map"}])
                image_messages = sent.await_args.kwargs["messages"]
                self.assertEqual(image_messages[0]["role"], "user")
                self.assertIn("hopeful", image_messages[0]["content"])
                sent.reset_mock()
                metadata.write_text("tone: darker\n", encoding="utf-8")
                with self.assertRaises(OpenAIError):
                    await app._create_with_role_rules(model="test/model", messages=canon)
                sent.assert_not_awaited()
                metadata.write_text("safety: invalid", encoding="utf-8")
                with self.assertRaises(OpenAIError):
                    await app._create_with_role_rules(model="test/model", messages=[{"role": "user", "content": "Hello"}])
                sent.assert_not_awaited()

    def test_base_canon_rejects_symlinked_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "BaseCanon"
            root.mkdir()
            outside = Path(directory) / "outside.md"
            outside.write_text("Private.", encoding="utf-8")
            try:
                (root / "overview.md").symlink_to(outside)
            except OSError as exc:
                self.skipTest(f"Creating symlinks is unavailable: {exc}")
            with self.assertRaises(base_canon.CanonError):
                base_canon.load_canon(root, "", [], "test/acting")

    def test_base_canon_images_and_strict_role_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = root / "images"
            images.mkdir()
            (images / "map.md").write_text("A red tower.", encoding="utf-8")
            (images / "map.png").write_bytes(b"\x89PNG\r\n\x1a\nx")
            messages = base_canon.load_canon(root, "map", [], "test/vision")
            self.assertIn("image_url", json.dumps(messages))
            self.assertIn("image_url", json.dumps(app.alternate_roles(messages)))
            with patch.dict(os.environ, {"OPENROUTER_TEXT_ONLY_MODELS": "test/text"}):
                text = base_canon.load_canon(root, "map", [], "test/text")
            self.assertIn("A red tower.", json.dumps(text))
            self.assertNotIn("image_url", json.dumps(text))
            with self.assertLogs("lanternkeeper", level="WARNING"):
                capped = base_canon.load_canon(root, "map", [], "test/vision", image_slots=0)
            self.assertNotIn("image_url", json.dumps(capped))

    async def test_base_canon_is_used_for_story_direct_and_ooc(self):
        self.authorize_player()
        state = app.game_states[123]
        state.tracking_enabled = False
        app.save_game_state(123, state)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "overview.md").write_text("The moon is green.", encoding="utf-8")
            request = AsyncMock(side_effect=[
                model_response("The moon rises."),
                SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Green.", tool_calls=[]))]),
                ooc_response("Green."),
            ])
            with patch.object(app, "BASECANON_DIR", root), patch.object(app.llm.chat.completions, "create", request):
                await main.on_message(make_message(content="I look up."))
                await main.on_message(make_message(content="!dm direct What color is the moon?", gm=True))
                await main.on_message(make_message(content="!dm ooc What color is the moon?", gm=True))
            self.assertEqual(request.await_count, 3)
            for call in request.await_args_list:
                self.assertIn("The moon is green.", json.dumps(call.kwargs["messages"]))

    async def test_base_canon_character_story_and_image_reach_story_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ("characters", "story", "images"):
                (root / folder).mkdir()
            (root / "characters" / "Borin.json").write_text(json.dumps(character_sheet()), encoding="utf-8")
            (root / "story" / "Old Road.md").write_text(
                "The old road leads to a ruined tower.", encoding="utf-8",
            )
            (root / "images" / "Ashford map.md").write_text(
                "The tower lies north of Ashford.", encoding="utf-8",
            )
            image = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "/x8AAwMCAO+/aN8AAAAASUVORK5CYII="
            )
            (root / "images" / "Ashford map.png").write_bytes(image)
            request = AsyncMock(return_value=model_response("You see the tower."))
            with patch.object(app, "BASECANON_DIR", root), \
                 patch.object(app.llm.chat.completions, "create", request):
                imported = make_message(content="!dm character import <@2> | Borin.json", gm=True)
                await main.on_message(imported)
                self.assertIn("Character imported", imported.reply.await_args.args[0])
                self.assertEqual(app.load_game_states()[123].players[2].name, "Borin")
                action = make_message(content="I follow the Old Road and study the Ashford map.", user_id=2)
                await main.on_message(action)
            request.assert_awaited_once()
            messages = request.await_args.kwargs["messages"]
            payload = json.dumps(messages)
            self.assertIn("The old road leads to a ruined tower.", payload)
            self.assertIn("The tower lies north of Ashford.", payload)
            self.assertIn("Borin", payload)
            self.assertTrue(any(
                part.get("image_url", {}).get("url") == "data:image/png;base64," + base64.b64encode(image).decode()
                for message in messages if isinstance(message.get("content"), list)
                for part in message["content"]
            ))
            self.assertIn("You see the tower.", action.reply.await_args.args[0])

    async def test_base_canon_error_does_not_save_story_turn(self):
        self.authorize_player()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "overview.md").write_bytes(b"\xff")
            request = AsyncMock()
            with patch.object(app, "BASECANON_DIR", root), patch.object(app.llm.chat.completions, "create", request):
                message = make_message(content="I look up.")
                await main.on_message(message)
            request.assert_not_awaited()
            self.assertIn("Could not read BaseCanon", message.reply.await_args.args[0])
            self.assertNotIn("123", app.campaign_transcripts)

    async def test_character_equipment_extraction_uses_canon_only_as_context(self):
        state = gamestate.GameStateManager()
        player = state.create_player(
            1, "Aria", "wizard", [10] * 6,
            description="A traveler", race="Human", background="An apprentice",
        )
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"additions": [], "replacements": []}'),
            finish_reason="stop",
        )])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Aria.md").write_text("Aria once lost a silver sword.", encoding="utf-8")
            request = AsyncMock(return_value=response)
            with patch.object(app, "BASECANON_DIR", root), patch.object(app.llm.chat.completions, "create", request):
                result = await real_extract_starting_equipment(player, 123, 1)
            self.assertIn("Aria once lost a silver sword.", json.dumps(request.await_args.kwargs["messages"]))
            self.assertEqual(result.inventory, player.inventory)
            self.assertNotIn("silver sword", result.inventory)

    def test_base_canon_switches_with_campaign_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first"
            second = Path(directory) / "second"
            first.mkdir()
            second.mkdir()
            (first / "overview.md").write_text("First setting", encoding="utf-8")
            (second / "overview.md").write_text("Second setting", encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", first):
                self.assertIn("First setting", json.dumps(app.base_canon_messages(123, "", "test/acting")))
            with patch.object(app, "BASECANON_DIR", second):
                result = json.dumps(app.base_canon_messages(123, "", "test/acting"))
                self.assertIn("Second setting", result)
                self.assertNotIn("First setting", result)

    def test_campaign_storage_is_nested_under_campaign_folder(self):
        self.assertEqual(app.CAMPAIGN_DIR, app.CAMPAIGNS_DIR / app.CAMPAIGN_NAME)
        self.assertEqual(app.BASECANON_DIR, app.CAMPAIGN_DIR / "BaseCanon")
        self.assertEqual(app.DYNAMICCONTENT_DIR, app.CAMPAIGN_DIR / "DynamicContent")

    def test_create_list_and_validate_named_campaign(self):
        with tempfile.TemporaryDirectory() as directory:
            campaigns_dir = Path(directory) / "Campaigns"
            with patch.object(app, "CAMPAIGNS_DIR", campaigns_dir), patch.object(
                app, "ACTIVE_CAMPAIGN_PATH", campaigns_dir / "current_campaign.txt"
            ):
                basecanon, dynamic = app.create_campaign("The Empty Keep")
                self.assertTrue(basecanon.is_dir())
                self.assertTrue(dynamic.is_dir())
                self.assertEqual(app.list_campaigns(), ["The Empty Keep"])
                with self.assertRaises(ValueError):
                    app.validate_campaign_name("../Unsafe")

    def test_character_import_prefers_new_pc_directory_and_supports_old_location(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            characters_dir = paths.base_canon / "characters"
            legacy = characters_dir / "Aria.json"
            preferred = characters_dir / "pcs" / "Aria.json"
            legacy.write_text('{"name": "Legacy"}', encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", paths.base_canon):
                self.assertEqual(characters.read_character_sheet("Aria.json")[0]["name"], "Legacy")
                preferred.write_text('{"name": "Current"}', encoding="utf-8")
                self.assertEqual(characters.read_character_sheet("Aria.json")[0]["name"], "Current")

    def test_save_and_load_named_campaign_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            campaigns_dir = root / "Campaigns"
            active_path = campaigns_dir / "current_campaign.txt"
            with patch.object(app, "CAMPAIGNS_DIR", campaigns_dir), patch.object(
                app, "ACTIVE_CAMPAIGN_PATH", active_path
            ), patch.object(app, "CAMPAIGN_NAME", app.CAMPAIGN_NAME), patch.object(
                app, "CAMPAIGN_DIR", app.CAMPAIGN_DIR
            ), patch.object(app, "BASECANON_DIR", app.BASECANON_DIR), patch.object(
                app, "DYNAMICCONTENT_DIR", app.DYNAMICCONTENT_DIR
            ), patch.object(app, "NOTES_PATH", app.NOTES_PATH), patch.object(
                app, "HISTORY_PATH", app.HISTORY_PATH
            ), patch.object(app, "SAVES_PATH", app.SAVES_PATH), patch.object(
                app, "GAME_STATE_PATH", app.GAME_STATE_PATH
            ), patch.object(app, "RUNTIME_PATH", app.RUNTIME_PATH):
                app.create_campaign("Test Campaign")
                app.set_active_campaign("Test Campaign")
                for path, folder, filename in (
                    (app.NOTES_PATH, "state", "campaign_notes.json"),
                    (app.HISTORY_PATH, "sessions", "campaign_history.json"),
                    (app.SAVES_PATH, "sessions", "campaign_saves.json"),
                    (app.GAME_STATE_PATH, "state", "game_state.json"),
                    (app.RUNTIME_PATH, "state", "campaign_runtime.json"),
                ):
                    self.assertEqual(path, campaigns_dir / "Test Campaign" / "DynamicContent" / folder / filename)
                app.campaign_notes["123"] = "The inn is flooded."
                app.saved_campaign_history["123"] = [{"role": "assistant", "content": "The door opens."}]
                app.campaign_transcripts["123"] = [{"role": "assistant", "content": "The door opens."}]
                app.campaign_saves["123"] = {"counter": 1, "saves": {"1": {
                    "saved_at": "2026-12-19", "history": [{"role": "assistant", "content": "Saved."}],
                }}}
                state = gamestate.GameStateManager()
                app.game_states[123] = state

                self.assertEqual(app.save_campaign_snapshot(123, "Test Campaign"), "Test Campaign")

                app.campaign_notes.pop("123")
                app.saved_campaign_history.pop("123")
                app.campaign_transcripts.pop("123")
                app.campaign_saves.pop("123")
                app.game_states.pop(123)

                self.assertEqual(app.load_campaign_snapshot(123, "Test Campaign"), "Test Campaign")
                self.assertEqual(app.campaign_notes["123"], "The inn is flooded.")
                self.assertEqual(app.saved_campaign_history["123"][0]["content"], "The door opens.")
                self.assertIn(123, app.game_states)

    async def test_dm_campaign_create_and_list_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            campaigns_dir = Path(directory) / "Campaigns"
            with patch.object(app, "CAMPAIGNS_DIR", campaigns_dir), patch.object(
                app, "ACTIVE_CAMPAIGN_PATH", campaigns_dir / "current_campaign.txt"
            ), patch.object(app, "CAMPAIGN_NAME", app.CAMPAIGN_NAME), patch.object(
                app, "CAMPAIGN_DIR", app.CAMPAIGN_DIR
            ), patch.object(app, "BASECANON_DIR", app.BASECANON_DIR), patch.object(
                app, "DYNAMICCONTENT_DIR", app.DYNAMICCONTENT_DIR
            ), patch.object(app, "NOTES_PATH", app.NOTES_PATH), patch.object(
                app, "HISTORY_PATH", app.HISTORY_PATH
            ), patch.object(app, "SAVES_PATH", app.SAVES_PATH), patch.object(
                app, "GAME_STATE_PATH", app.GAME_STATE_PATH
            ), patch.object(app, "RUNTIME_PATH", app.RUNTIME_PATH):
                app.game_states[123] = gamestate.GameStateManager()
                message = make_message(content="!dm campaign create The Empty Keep", gm=True)
                await main.on_message(message)
                message.reply.assert_awaited_once()
                self.assertIn("The Empty Keep", message.reply.await_args.args[0])
                self.assertTrue((campaigns_dir / "The Empty Keep" / "BaseCanon").is_dir())
                self.assertTrue((campaigns_dir / "The Empty Keep" / "DynamicContent").is_dir())

                message = make_message(content="!dm campaign list", gm=True)
                await main.on_message(message)
                self.assertIn("The Empty Keep (active)", message.reply.await_args.args[0])

    async def test_campaign_reply_network_failure_does_not_report_operation_failure(self):
        import aiohttp

        for action, target in (
            ("create", "create_campaign"), ("save", "save_campaign_snapshot"),
            ("load", "load_campaign_snapshot"),
        ):
            for error in (ConnectionResetError("connection lost"), aiohttp.ClientConnectionError("connection lost")):
                with self.subTest(action=action, error=type(error).__name__):
                    message = make_message(content=f"!dm campaign {action} Example", gm=True)
                    message.reply = AsyncMock(side_effect=[error, None])
                    with patch.object(app, target, return_value="Example") as operation, \
                         patch.object(app, "set_active_campaign"), \
                         self.assertLogs("lanternkeeper", level="ERROR") as logs:
                        await story.handle_dm_command(message, message.content)
                    operation.assert_called_once()
                    message.reply.assert_awaited_once()
                    self.assertIn("completed", "\n".join(logs.output))
                    self.assertIn("confirmation", "\n".join(logs.output))

    async def test_campaign_create_storage_failure_is_reported(self):
        message = make_message(content="!dm campaign create Example", gm=True)
        with patch.object(app, "create_campaign", side_effect=OSError("disk unavailable")), \
             patch.object(app, "set_active_campaign") as activate, \
             self.assertLogs("lanternkeeper", level="ERROR"):
            await story.handle_dm_command(message, message.content)
        activate.assert_not_called()
        message.reply.assert_awaited_once_with("Could not create campaign: disk unavailable")

    def test_startup_leaves_legacy_files_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            project_root = Path(directory)
            legacy_dir = project_root / "DynamicContent"
            legacy_dir.mkdir()
            dynamic_dir = project_root / "Campaigns" / "First Campaign" / "DynamicContent"
            dynamic_dir.mkdir(parents=True)
            filenames = ("campaign_notes.json", "campaign_history.json", "campaign_saves.json", "game_state.json")
            for name in filenames:
                (project_root / name).write_text("root file", encoding="utf-8")
                (legacy_dir / name).write_text("legacy file", encoding="utf-8")
            (dynamic_dir / "campaign_notes.json").write_text('{"123": "existing"}', encoding="utf-8")

            module = project_root / "src" / "discord_frontend" / "bot_context.py"
            module.parent.mkdir(parents=True)
            module.write_text(Path(app.__file__).read_text(encoding="utf-8"), encoding="utf-8")
            env = {**os.environ, "LOG_MODEL_IO": "false"}
            code = (
                "import runpy, sys; from pathlib import Path; "
                "context = runpy.run_path(sys.argv[1]); "
                "expected = Path(sys.argv[1]).resolve().parents[2] / 'Campaigns' / 'First Campaign' / 'DynamicContent'; "
                "assert context['campaign_notes'] == {'123': 'existing'}; "
                "assert all(context[key] == expected / folder / name for key, folder, name in "
                "[('NOTES_PATH', 'state', 'campaign_notes.json'), ('HISTORY_PATH', 'sessions', 'campaign_history.json'), "
                "('SAVES_PATH', 'sessions', 'campaign_saves.json'), ('GAME_STATE_PATH', 'state', 'game_state.json'), "
                "('RUNTIME_PATH', 'state', 'campaign_runtime.json')])"
            )
            result = subprocess.run(
                [sys.executable, "-c", code, str(module)], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in filenames:
                self.assertEqual((project_root / name).read_text(encoding="utf-8"), "root file")
                self.assertEqual((legacy_dir / name).read_text(encoding="utf-8"), "legacy file")
                if name != "campaign_notes.json":
                    self.assertFalse((dynamic_dir / name).exists())
            self.assertEqual((dynamic_dir / "campaign_notes.json").read_text(encoding="utf-8"), '{"123": "existing"}')

    def test_save_json_file_creates_missing_parent_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing" / "DynamicContent" / "campaign_notes.json"
            app.save_json_file(path, {"123": "Flooded inn"})
            self.assertTrue(path.exists())
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"123": "Flooded inn"})

    def test_dm_response_parser_tolerates_model_formats(self):
        from src.discord_frontend.message_handlers import handle_dm_response
        from openai import OpenAIError
        plain = '{"narrative": "The door opens.", "check_ability": null}'
        self.assertEqual(handle_dm_response(plain), ("The door opens.", None))
        fenced = '```json\n{"narrative": "Roll.", "check_ability": "Dexterity"}\n```'
        self.assertEqual(handle_dm_response(fenced), ("Roll.", "dexterity"))
        wrapped = 'Here you go: {"narrative": "Hi."} Enjoy!'
        self.assertEqual(handle_dm_response(wrapped), ("Hi.", None))
        from core.model_json import parse_model_json
        self.assertEqual(parse_model_json('```json\n{"revisions": []}\n```'), {"revisions": []})
        self.assertIsNone(parse_model_json("no json here"))
        self.assertEqual(handle_dm_response("The wind howls."), ("The wind howls.", None))
        with self.assertRaises(OpenAIError):
            handle_dm_response('{"narrative": "x", "check_ability": "luck"}')
        with self.assertRaises(OpenAIError):
            handle_dm_response('{"story": "x"}')
        with self.assertRaises(OpenAIError):
            handle_dm_response("   ")

    def setUp(self):
        characters.character_imports.clear()
        app.campaign_sessions.clear()
        app.channel_locks.clear()
        app.channel_modes.clear()
        story._summary_cache.clear()
        model_patcher = patch.multiple(
            app,
            MODEL="test/acting",
            PLANNING_MODEL="test/planner",
            CONVERSATION_MODEL="gryphe/mythomax-l2-13b",
            TOOL_MODEL="test/tools",
        )
        model_patcher.start()
        self.addCleanup(model_patcher.stop)
        env_patcher = patch.dict(os.environ, {"OPENROUTER_TEXT_ONLY_MODELS": "test/text-only"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        patcher = patch.object(story, "_SUMMARY_SEGMENT_CHARS", 8000)
        patcher.start()
        self.addCleanup(patcher.stop)
        app.campaign_notes.clear()
        app.campaign_transcripts.clear()
        app.saved_campaign_history.clear()
        app.game_states.clear()
        app.history_rewrites.clear()
        app.ooc_proposals.clear()
        app.player_api_keys.clear()
        app.pending_api_keys.clear()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        campaigns_dir = Path(directory.name) / "Campaigns"
        campaign_dir = campaigns_dir / "Test Campaign"
        paths = prepare_campaign(campaign_dir)
        for name, value in (
            ("CAMPAIGNS_DIR", campaigns_dir), ("CAMPAIGN_NAME", "Test Campaign"),
            ("CAMPAIGN_DIR", campaign_dir), ("ACTIVE_CAMPAIGN_PATH", campaigns_dir / "current_campaign.txt"),
            ("BASECANON_DIR", paths.base_canon), ("DYNAMICCONTENT_DIR", paths.dynamic),
        ):
            campaign_patch = patch.object(app, name, value)
            campaign_patch.start()
            self.addCleanup(campaign_patch.stop)
        from core.llm_logger import AuditConfig, AuditStore, LLMLogger
        audit = AuditStore(Path(directory.name) / "logs", AuditConfig(retries=0))
        for name, value in (("audit_store", audit), ("llm_audit", LLMLogger(audit, "test-key"))):
            audit_patch = patch.object(app, name, value)
            audit_patch.start()
            self.addCleanup(audit_patch.stop)
        notes_path = patch.object(app, "NOTES_PATH", Path(directory.name) / "notes.json")
        notes_path.start()
        self.addCleanup(notes_path.stop)
        history_path = patch.object(app, "HISTORY_PATH", Path(directory.name) / "history.json")
        history_path.start()
        self.addCleanup(history_path.stop)
        saves_path = patch.object(app, "SAVES_PATH", Path(directory.name) / "saves.json")
        saves_path.start()
        self.addCleanup(saves_path.stop)
        app.campaign_saves.clear()
        game_state_path = patch.object(app, "GAME_STATE_PATH", Path(directory.name) / "game_state.json")
        game_state_path.start()
        self.addCleanup(game_state_path.stop)
        equipment = patch.object(
            characters, "extract_starting_equipment",
            new=AsyncMock(side_effect=lambda player, channel_id, user_id: characters.EquipmentExtraction(
                player.inventory.copy()
            )),
        )
        equipment.start()
        self.addCleanup(equipment.stop)
        scene_selection = patch.object(
            campaign_tracking, "generate_scene_selection", new=AsyncMock(return_value=None),
        )
        scene_selection.start()
        self.addCleanup(scene_selection.stop)
        scene_preflight = patch.object(
            campaign_tracking, "ensure_active_scene", new=AsyncMock(return_value=(True, None)),
        )
        scene_preflight.start()
        self.addCleanup(scene_preflight.stop)

    def authorize_player(self):
        state = app.game_states.get(123, gamestate.GameStateManager())
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        state.tracking_enabled = True
        app.save_game_state(123, state)

    async def test_character_stats_are_used_by_all_creation_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            sheet = character_sheet()
            sheet.update(initiative=-2, speed=25.5)
            (root / "characters" / "Borin.json").write_text(json.dumps(sheet), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                await main.on_message(make_message(
                    content="!character create Aria | Wizard | 10 14 12 18 13 8 | Tall | Human | Sage",
                    user_id=1,
                ))
                await main.on_message(make_message(
                    content="!dm character create <@3> | Bryn | Wizard | 10 8 12 18 13 8 | Tall | Human | Sage",
                    gm=True,
                ))
                await main.on_message(make_message(content="!dm character import <@2> | Borin.json", gm=True))
            players = app.load_game_states()[123].players
            for player in players.values():
                self.assertIsInstance(player, characters.CharacterStats)
            self.assertEqual((players[1].initiative, players[1].speed), (2, 30))
            self.assertEqual((players[3].initiative, players[3].speed), (-1, 30))
            self.assertEqual((players[2].initiative, players[2].speed), (-2, 25.5))
            self.assertEqual((players[1].health, players[1].mana), (players[1].max_health, players[1].max_mana))

    def test_character_stats_legacy_save_and_invalid_values(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10, 15, 10, 10, 10, 10],
                            description="Tall", race="Human", background="Sage")
        saved = state.to_dict()
        del saved["players"][0]["initiative"]
        del saved["players"][0]["speed"]
        restored = gamestate.GameStateManager.from_dict(saved)
        player = restored.players[1]
        self.assertIsInstance(player, characters.CharacterStats)
        self.assertEqual((player.initiative, player.speed), (2, 30))
        self.assertEqual(restored.to_dict()["players"][0]["initiative"], 2)
        self.assertEqual(restored.to_dict()["players"][0]["speed"], 30)
        for field, value in (("initiative", True), ("initiative", 1.5), ("speed", -1),
                             ("speed", float("nan")), ("speed", float("inf")), ("speed", True)):
            invalid = copy.deepcopy(saved)
            invalid["players"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                gamestate.GameStateManager.from_dict(invalid)

    async def test_character_import_and_command_share_creation_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            sheet = root / "characters" / "Borin.json"
            sheet.write_text(json.dumps(character_sheet()), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root), \
                 patch.object(characters, "create_character", wraps=characters.create_character) as create:
                imported = make_message(content="!dm character import <@2> | Borin.json", gm=True)
                await main.on_message(imported)
                command = make_message(
                    content="!dm character create <@3> | Aria | Wizard | 10 10 10 10 10 10 | Tall | Human | Sage",
                    gm=True,
                )
                await main.on_message(command)
            self.assertEqual(create.await_count, 2)
            saved = app.load_game_states()[123]
            self.assertEqual(saved.players[2].name, "Borin")
            self.assertEqual(saved.players[2].inventory, ["Axe", "Shield"])
            self.assertEqual(saved.players[2].health, 70)
            self.assertEqual(saved.players[2].gold, 20)
            self.assertEqual(saved.players[3].name, "Aria")
            self.assertIn("Character imported", imported.reply.await_args.args[0])

    async def test_character_import_allows_custom_abilities_and_infers_maxima(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters" / "pcs").mkdir(parents=True)
            sheet = {
                **character_sheet(), "class": "Barbarian", "level": 1,
                "scores": [18, 17, 16, 10, 10, 16],
                "health": 250, "mana": 90, "max_health_override": None,
                "learned_abilities": ["Rage", "War Cry", "Custom Feat"],
            }
            (root / "characters" / "pcs" / "Grug.json").write_text(json.dumps(sheet), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                message = make_message(content="!dm character import <@2> | Grug.json", gm=True)
                await main.on_message(message)
            self.assertIn("Character imported", message.reply.await_args.args[0])
            player = app.load_game_states()[123].players[2]
            self.assertEqual((player.health, player.max_health, player.max_health_override), (250, 250, 250))
            self.assertEqual((player.mana, player.max_mana, player.max_mana_override), (90, 90, 90))
            self.assertEqual(player.learned_abilities, ["Rage", "War Cry", "Custom Feat"])
            self.assertTrue(player.allow_custom_abilities)
            update = make_message(content='!dm character set <@2> | learned_abilities | ["Rage", "Big Stomp"]', gm=True)
            await main.on_message(update)
            self.assertIn("Updated", update.reply.await_args.args[0])
            self.assertEqual(app.load_game_states()[123].players[2].learned_abilities, ["Rage", "Big Stomp"])
            with self.assertRaises(ValueError):
                campaign_tracking.apply_model_tool(
                    app.game_states[123], "update_character_skills",
                    json.dumps({"character": "<@2>", "action": "add", "skill": "Invented Ability"}),
                )
            self.assertEqual(app.load_game_states()[123].players[2].learned_abilities, ["Rage", "Big Stomp"])

    async def test_character_import_rejects_conflicting_maxima_and_invalid_custom_abilities(self):
        for change in (
            {"health": 250, "max_health_override": 200},
            {"mana": 90, "max_mana_override": 80},
            {"health": True},
            {"mana": -1},
            {"learned_abilities": [""]},
            {"learned_abilities": ["Rage\nOther"]},
            {"learned_abilities": [123]},
        ):
            with self.subTest(change=change):
                state = gamestate.GameStateManager()
                with self.assertRaises(ValueError):
                    await characters.create_character(
                        state, 2, {**character_sheet(), **change}, 123, 1, freeform_import=True,
                    )

    async def test_character_import_preserves_explicit_and_derived_maxima(self):
        for change, expected in (
            ({"health": 70, "mana": 30}, (110, None, 50, None)),
            ({"health": 70, "mana": 30, "max_health_override": 300, "max_mana_override": 120},
             (300, 300, 120, 120)),
        ):
            with self.subTest(change=change):
                player, _ = await characters.create_character(
                    gamestate.GameStateManager(), 2, {**character_sheet(), **change}, 123, 1, freeform_import=True,
                )
                self.assertEqual(
                    (player.max_health, player.max_health_override, player.max_mana, player.max_mana_override),
                    expected,
                )

    def test_import_ability_policy_defaults_safely_for_existing_saved_characters(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Tall", race="Human", background="Sage")
        saved = state.to_dict()
        del saved["players"][0]["allow_custom_abilities"]
        loaded = gamestate.GameStateManager.from_dict(saved)
        self.assertFalse(loaded.players[1].allow_custom_abilities)
        saved["players"][0]["allow_custom_abilities"] = "true"
        with self.assertRaises(ValueError):
            gamestate.GameStateManager.from_dict(saved)

    async def test_character_import_replacement_requires_current_preview(self):
        self.authorize_player()
        state = app.game_states[123]
        state.party.add("player:1")
        state.scenes["inn"] = gamestate.Scene("Inn", entities=["player:1"])
        app.save_game_state(123, state)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            sheet = root / "characters" / "Borin.json"
            sheet.write_text(json.dumps(character_sheet()), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                command = "!dm character import <@1> | Borin.json"
                preview = make_message(content=command, gm=True)
                await main.on_message(preview)
                self.assertIn("Confirm within 10 minutes", preview.reply.await_args.args[0])
                self.assertEqual(app.load_game_states()[123].players[1].name, "Aria")
                sheet.write_text(json.dumps({**character_sheet(), "gold": 21}), encoding="utf-8")
                stale = make_message(content=command + " | confirm", gm=True)
                await main.on_message(stale)
                self.assertIn("preview missing or changed", stale.reply.await_args.args[0])
                self.assertEqual(app.load_game_states()[123].players[1].name, "Aria")
                await main.on_message(make_message(content=command, gm=True))
                confirmed = make_message(content=command + " | confirm", gm=True)
                await main.on_message(confirmed)
            saved = app.load_game_states()[123]
            self.assertEqual(saved.players[1].name, "Borin")
            self.assertEqual(saved.players[1].gold, 21)
            self.assertNotIn("player:1", saved.party)
            self.assertNotIn("player:1", saved.scenes["inn"].entities)

    async def test_character_import_rejects_bad_sheets_and_pending_checks(self):
        self.authorize_player()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            path = root / "characters" / "Borin.json"
            path.write_text(json.dumps({**character_sheet(), "scores": [99] * 6}), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                for filename in ("../Borin.json", "Borin.json"):
                    message = make_message(content=f"!dm character import <@2> | {filename}", gm=True)
                    await main.on_message(message)
                    self.assertIn("Could not import character", message.reply.await_args.args[0])
                path.write_text(json.dumps(character_sheet()), encoding="utf-8")
                app.game_states[123].pending_checks[1] = gamestate.PendingCheck("strength", "open door")
                blocked = make_message(content="!dm character import <@1> | Borin.json", gm=True)
                await main.on_message(blocked)
                self.assertIn("pending check", blocked.reply.await_args.args[0])
            self.assertEqual(app.game_states[123].players[1].name, "Aria")
            self.assertNotIn(2, app.game_states[123].players)

    async def test_character_import_confirmation_checks_requester_and_saved_state(self):
        self.authorize_player()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            (root / "characters" / "Borin.json").write_text(json.dumps(character_sheet()), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                command = "!dm character import <@1> | Borin.json"
                await main.on_message(make_message(content=command, gm=True, user_id=2))
                wrong_dm = make_message(content=command + " | confirm", gm=True, user_id=3)
                await main.on_message(wrong_dm)
                self.assertIn("preview missing or changed", wrong_dm.reply.await_args.args[0])
                await main.on_message(make_message(content=command, gm=True, user_id=2))
                app.game_states[123].players[1].gold = 42
                app.save_game_state(123, app.game_states[123])
                stale = make_message(content=command + " | confirm", gm=True, user_id=2)
                await main.on_message(stale)
                self.assertIn("preview missing or changed", stale.reply.await_args.args[0])
            self.assertEqual(app.load_game_states()[123].players[1].name, "Aria")
            self.assertEqual(app.load_game_states()[123].players[1].gold, 42)

    async def test_character_import_save_failure_preserves_existing_character(self):
        self.authorize_player()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            (root / "characters" / "Borin.json").write_text(json.dumps(character_sheet()), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                command = "!dm character import <@1> | Borin.json"
                await main.on_message(make_message(content=command, gm=True))
                with patch.object(app, "save_game_state", side_effect=OSError("disk full")), \
                     self.assertLogs("lanternkeeper", level="ERROR"):
                    confirmation = make_message(content=command + " | confirm", gm=True)
                    await main.on_message(confirmation)
                self.assertIn("Could not read or save", confirmation.reply.await_args.args[0])
            self.assertEqual(app.game_states[123].players[1].name, "Aria")
            self.assertEqual(app.load_game_states()[123].players[1].name, "Aria")

    async def test_character_import_without_inventory_uses_equipment_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            data = character_sheet()
            del data["inventory"]
            (root / "characters" / "Borin.json").write_text(json.dumps(data), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root):
                message = make_message(content="!dm character import <@2> | Borin.json", gm=True)
                await main.on_message(message)
            characters.extract_starting_equipment.assert_awaited_once()
            self.assertEqual(app.load_game_states()[123].players[2].name, "Borin")

    async def test_character_import_reports_ignored_equipment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "characters").mkdir()
            data = character_sheet()
            del data["inventory"]
            (root / "characters" / "Borin.json").write_text(json.dumps(data), encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", root), patch.object(
                characters, "extract_starting_equipment",
                new=AsyncMock(return_value=characters.EquipmentExtraction(["Axe"], 1)),
            ):
                message = make_message(content="!dm character import <@2> | Borin.json", gm=True)
                await main.on_message(message)
            self.assertIn("equipment was ignored", message.reply.await_args.args[0])

    async def test_dm_help_and_unknown_command_include_history_and_other_commands(self):
        for content in ("!dm help", "!dm unknown"):
            message = make_message(content=content, gm=True)
            await main.on_message(message)
            reply = message.reply.await_args.args[0]
            for command in ("history save|saves|show|clear", "history load <number>",
                            "history rewrite <instructions|confirm|cancel>",
                            "act @user | <action>", "image [details]"):
                self.assertIn(command, reply)
            self.assertLessEqual(len(reply), 2000)

    async def test_command_tree_selects_one_nested_handler_or_fallback(self):
        selected = AsyncMock(return_value=True)
        fallback = AsyncMock(return_value=None)
        leaf = story.LeafCommand((), selected, lambda ctx: len(ctx.parts) == 3)
        tree = story.GroupCommand(None, (
            story.GroupCommand("model", (leaf,)),
            story.LeafCommand((), fallback),
        ))
        message = make_message(gm=True)
        ctx = story.DMCommandContext(message, "!dm model acting", 123, None, ["!dm", "model", "acting"], "model", None)
        self.assertIs(tree.accept(story.DispatchVisitor(ctx)), leaf)
        self.assertTrue(await tree.execute(ctx))
        selected.assert_awaited_once_with(ctx)
        fallback.assert_not_awaited()

        invalid = story.DMCommandContext(message, "!dm model", 123, None, ["!dm", "model"], "model", None)
        self.assertIsNone(await tree.execute(invalid))
        fallback.assert_awaited_once_with(invalid)
        selected.assert_awaited_once()

    async def test_malformed_nested_dm_commands_still_show_help(self):
        for content in ("!dm model acting extra", "!dm state unknown", "!dm creation other"):
            with self.subTest(content=content):
                message = make_message(content=content, gm=True)
                await story.handle_dm_command(message, content)
                self.assertIn("Commands:", message.reply.await_args.args[0])

    async def test_dm_review_commands_gate_generated_content_and_deltas(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            canon = paths.base_canon / "locations" / "sites" / "Tower.md"
            canon.write_text("A standing tower.", encoding="utf-8")
            with patch.object(app, "BASECANON_DIR", paths.base_canon), \
                 patch.object(app, "DYNAMICCONTENT_DIR", paths.dynamic):
                denied = make_message(content="!dm generated add npcs | Mira | A smith", gm=False)
                await story.handle_dm_command(denied, denied.content)
                self.assertEqual(list_entries(paths.dynamic, "npcs"), [])
                for content in (
                    "!dm generated add npcs | Mira | A smith",
                    "!dm delta add locations/sites/Tower.md | Tower fire | The tower burned.",
                ):
                    message = make_message(content=content, gm=True)
                    self.assertTrue(await story.handle_dm_command(message, content))
                npc = list_entries(paths.dynamic, "npcs")[0]
                delta = list_entries(paths.dynamic, "deltas")[0]
                self.assertNotIn("A smith", str(app.base_canon_messages(123, "Mira Tower", "test/model")))
                for content in (
                    f"!dm generated review npcs | {npc['id']} | approve",
                    f"!dm delta review {delta['id']} | approve",
                ):
                    message = make_message(content=content, gm=True)
                    self.assertTrue(await story.handle_dm_command(message, content))
                context = str(app.base_canon_messages(123, "Mira Tower", "test/model"))
                self.assertIn("A smith", context)
                self.assertIn("The tower burned.", context)
                self.assertEqual(canon.read_text(encoding="utf-8"), "A standing tower.")

    async def test_bulk_generated_approval_validates_and_only_approves_unreviewed_for_all(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            entries = [
                add_entry(paths.dynamic, "npcs", name, f"Details for {name}.")
                for name in ("Mira", "Borin", "Keel", "Rejected")
            ]
            location = add_entry(paths.dynamic, "locations", "Tower", "A tower.")
            review_entry(paths.dynamic, "npcs", entries[3]["id"], "rejected")
            with patch.object(app, "BASECANON_DIR", paths.base_canon), \
                 patch.object(app, "DYNAMICCONTENT_DIR", paths.dynamic):
                denied = make_message(content="!dm generated review npcs approve all", gm=False)
                await story.handle_dm_command(denied, denied.content)
                self.assertEqual(len(list_entries(paths.dynamic, "npcs", "unreviewed")), 3)

                for ids in (f"{entries[0]['id']}, {'0' * 32}", f"{entries[0]['id']}, {entries[0]['id']}"):
                    command = f"!dm generated review npcs | {ids} | approve"
                    message = make_message(content=command, gm=True)
                    await story.handle_dm_command(message, command)
                    self.assertIn("Could not process", message.reply.await_args.args[0])
                    self.assertEqual(len(list_entries(paths.dynamic, "npcs", "unreviewed")), 3)

                command = "!dm generated review npcs | all | reject"
                message = make_message(content=command, gm=True)
                await story.handle_dm_command(message, command)
                self.assertIn("Bulk review supports approval only", message.reply.await_args.args[0])
                self.assertEqual(len(list_entries(paths.dynamic, "npcs", "unreviewed")), 3)

                command = f"!dm generated review npcs | {entries[0]['id']}, {entries[1]['id']} | approve"
                message = make_message(content=command, gm=True)
                await story.handle_dm_command(message, command)
                self.assertIn("Approved 2", message.reply.await_args.args[0])

                command = "!dm generated review npcs approve all"
                message = make_message(content=command, gm=True)
                await story.handle_dm_command(message, command)
                self.assertIn("Approved 1", message.reply.await_args.args[0])
                self.assertEqual(len(list_entries(paths.dynamic, "npcs", "approved")), 3)
                self.assertEqual(list_entries(paths.dynamic, "npcs", "rejected")[0]["id"], entries[3]["id"])
                self.assertEqual(list_entries(paths.dynamic, "locations", "unreviewed")[0]["id"], location["id"])

                message = make_message(content=command, gm=True)
                await story.handle_dm_command(message, command)
                self.assertIn("Approved 0", message.reply.await_args.args[0])
                command = "!dm generated review locations | all | approve"
                message = make_message(content=command, gm=True)
                await story.handle_dm_command(message, command)
                self.assertIn("Approved 1", message.reply.await_args.args[0])

    async def test_bulk_generated_approval_reports_partial_write_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            for name in ("Mira", "Borin"):
                add_entry(paths.dynamic, "npcs", name, "A traveler.")
            original_review = review_management.review_entry
            calls = 0

            def fail_second(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("disk failure")
                return original_review(*args, **kwargs)

            command = "!dm generated review npcs approve all"
            message = make_message(content=command, gm=True)
            with patch.object(app, "BASECANON_DIR", paths.base_canon), \
                 patch.object(app, "DYNAMICCONTENT_DIR", paths.dynamic), \
                 patch.object(review_management, "review_entry", side_effect=fail_second), \
                 self.assertLogs("lanternkeeper", level="ERROR"):
                await story.handle_dm_command(message, command)
            self.assertIn("Confirmed 1 of 2 approvals before an error", message.reply.await_args.args[0])
            self.assertEqual(len(list_entries(paths.dynamic, "npcs", "approved")), 1)
            self.assertEqual(len(list_entries(paths.dynamic, "npcs", "unreviewed")), 1)

    async def test_opt_in_capture_queues_only_after_a_story_response(self):
        self.authorize_player()
        request = AsyncMock(return_value=model_response("Mira the smith arrives."))
        capture = AsyncMock(return_value=[])
        with patch.object(app, "AUTO_CAPTURE_GENERATED", True), \
             patch.object(app.llm.chat.completions, "create", request), \
             patch.object(handlers, "capture_generated", capture):
            message = make_message(content="I enter the village.")
            await main.on_message(message)
        capture.assert_awaited_once()
        self.assertEqual(capture.await_args.args[2], "Mira the smith arrives.")

    async def test_capture_failure_reports_that_the_story_was_delivered(self):
        self.authorize_player()
        request = AsyncMock(return_value=model_response("The door opens."))
        with patch.object(app, "AUTO_CAPTURE_GENERATED", True), \
             patch.object(app.llm.chat.completions, "create", request), \
             patch.object(handlers, "capture_generated", AsyncMock(side_effect=ValueError("invalid extraction"))), \
             self.assertLogs("lanternkeeper", level="ERROR"):
            message = make_message(content="I open the door.")
            await main.on_message(message)
        self.assertIn("The door opens.", message.reply.await_args.args[0])
        self.assertIn("could not be fully queued", message.channel.send.await_args.args[0])

    async def test_tracking_off_sends_no_tools_and_command_toggles(self):
        self.authorize_player()
        state = app.game_states[123]
        state.tracking_enabled = False
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[model_response("You swing.")])
        with patch.object(app.llm.chat.completions, "create", request):
            message = make_message(content="I swing my sword.")
            await main.on_message(message)
        self.assertNotIn("tools", request.await_args.kwargs)
        self.assertIn("You swing", message.reply.await_args.args[0])
        toggle = make_message(content="!dm tracking on", gm=True)
        await main.on_message(toggle)
        self.assertTrue(app.load_game_states()[123].tracking_enabled)
        self.assertIn("Tracking is now on", toggle.reply.await_args.args[0])

    async def test_dm_acts_for_character_and_roll_belongs_to_assigned_player(self):
        self.authorize_player()
        state = app.game_states[123]
        state.create_player(2, "Borin", "fighter", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[model_response("", "strength"), model_response("Borin heaves the gate.")])
        with patch.object(app.llm.chat.completions, "create", request), \
             patch.object(characters.random, "randint", return_value=12):
            denied = make_message(content="!dm act <@2> | Borin pushes the gate", user_id=1)
            await main.on_message(denied)
            self.assertIn("Only members with DM privileges", denied.reply.await_args.args[0])
            act = make_message(content="!dm act <@2> | Borin pushes the gate", gm=True, user_id=9)
            await main.on_message(act)
            self.assertIn("<@2>", act.reply.await_args.args[0])
            saved = app.load_game_states()[123].pending_checks
            self.assertEqual(list(saved), [2])
            self.assertIn("DM acting for Borin", request.await_args_list[0].kwargs["messages"][-1]["content"])
            roll = make_message(content="!character roll strength", user_id=2)
            await main.on_message(roll)
        self.assertIn("Borin heaves the gate", roll.reply.await_args_list[-1].args[0])
        self.assertFalse(app.load_game_states()[123].pending_checks)

    async def test_current_scenes_and_automatic_scene_transitions(self):
        self.authorize_player()
        app.player_api_keys[1] = "test-player-key"
        empty = make_message(content="!dm scene show", gm=True)
        await main.on_message(empty)
        self.assertIn("No active scenes", empty.reply.await_args.args[0])
        request = AsyncMock(side_effect=[
            model_response("You enter the old lighthouse."),
            tool_response(("select_current_scene", {
                "status": "new", "name": "Old Lighthouse", "description": "A weathered coastal lighthouse.",
            })),
            model_response("The lamp flickers."),
            tool_response(("update_campaign_tracking", {"command": "!dm scene create Sea Cave | A cave beside the sea."})),
            model_response("You enter a sea cave."),
        ])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ):
            for text in ("I enter the lighthouse.", "I inspect the lamp.", "I enter the sea cave."):
                await main.on_message(make_message(content=text))
        state = app.load_game_states()[123]
        self.assertEqual(state.active_scenes, {"old lighthouse", "sea cave"})
        self.assertEqual(len(state.scenes), 2)
        self.assertEqual(state.scenes["old lighthouse"].description, "A weathered coastal lighthouse.")
        selection_request = request.await_args_list[1].kwargs
        self.assertEqual(selection_request["tool_choice"]["function"]["name"], "select_current_scene")
        self.assertEqual(selection_request["extra_headers"], {"Authorization": "Bearer test-player-key"})
        self.assertIn("I enter the lighthouse.", str(selection_request["messages"]))
        current = make_message(content="!dm scene current", gm=True)
        await main.on_message(current)
        self.assertIn("Old Lighthouse", current.reply.await_args.args[0])
        self.assertIn("Sea Cave", current.reply.await_args.args[0])
        shown = make_message(content="!dm scene show", gm=True)
        await main.on_message(shown)
        self.assertIn("Old Lighthouse", shown.reply.await_args.args[0])
        self.assertIn("Sea Cave", shown.reply.await_args.args[0])

    async def test_scene_preflight_creates_scene_before_story_tools(self):
        self.authorize_player()
        request = AsyncMock(side_effect=[
            tool_response(("select_current_scene", {"status": "new", "name": "Forest",
                                                    "description": "A forest."})),
            model_response("", "strength"),
        ])
        with patch.object(campaign_tracking, "ensure_active_scene", real_ensure_active_scene), \
             patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), \
             patch.object(app.llm.chat.completions, "create", request):
            message = make_message(content="In the forest, I push the boulder.")
            await main.on_message(message)
        saved = app.load_game_states()[123]
        self.assertIn("forest", saved.active_scenes)
        self.assertIn(1, saved.pending_checks)
        self.assertIn("Forest", str(request.await_args_list[1].kwargs["messages"]))
        self.assertIn("!character roll strength", message.reply.await_args.args[0])

    async def test_unknown_scene_asks_location_and_preserves_saved_roll(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open door", "Strength check: 12 +0 = 12.")
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[
            tool_response(("select_current_scene", {"status": "unknown", "name": None, "description": None})),
            tool_response(("select_current_scene", {"status": "new", "name": "Cave", "description": "A cave."})),
            model_response("The door opens."),
            tool_response(("select_current_scene", {"status": "existing", "name": "Cave", "description": None})),
        ])
        with patch.object(campaign_tracking, "ensure_active_scene", real_ensure_active_scene), \
             patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), \
             patch.object(app.llm.chat.completions, "create", request), \
             patch.object(characters.random, "randint") as dice:
            missing = make_message(content="!character roll strength")
            await main.on_message(missing)
            self.assertIn("Where does this action take place?", missing.reply.await_args_list[-1].args[0])
            self.assertIn("Your roll is saved", missing.reply.await_args_list[-1].args[0])
            self.assertIn(1, app.load_game_states()[123].pending_checks)
            self.assertFalse(app.load_game_states()[123].scenes)
            followup = make_message(content="Inside the cave.")
            await main.on_message(followup)
        dice.assert_not_called()
        self.assertIn("The door opens", followup.reply.await_args.args[0])
        self.assertIn("cave", app.load_game_states()[123].active_scenes)
        self.assertNotIn(1, app.load_game_states()[123].pending_checks)

    async def test_current_scene_view_includes_members_but_not_inactive_scenes(self):
        self.authorize_player()
        state = app.game_states[123]
        for command in (
            "!dm scene create Road | A road",
            "!dm scene create Inn | An inn",
            "!dm scene deactivate Inn",
            "!dm entity create Wolf | A wolf",
            "!dm entity set Wolf | hp | 8",
            "!dm scene enter Road | Wolf",
        ):
            campaign_tracking.apply_tracking_change(state, command)
        app.save_game_state(123, state)
        message = make_message(content="!dm scene show", gm=True)
        await main.on_message(message)
        self.assertIn("Road", message.reply.await_args.args[0])
        self.assertIn("Wolf: A wolf; HP 8/?", message.reply.await_args.args[0])
        self.assertNotIn("Inn", message.reply.await_args.args[0])
        inactive = make_message(content="!dm scene show Inn", gm=True)
        await main.on_message(inactive)
        self.assertIn("Inn: An inn", inactive.reply.await_args.args[0])

    async def test_scene_selection_invalid_response_fails_without_saving_story(self):
        self.authorize_player()
        invalid = tool_response(("select_current_scene", {
            "status": "existing", "name": "Unknown", "description": None,
        }))
        request = AsyncMock(side_effect=[
            model_response("The road winds north."), invalid, invalid, model_response("The road winds on."),
        ])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ):
            message = make_message(content="I follow the road.")
            await main.on_message(message)
        self.assertEqual(request.await_count, 4)
        self.assertIn("The road winds on", message.reply.await_args.args[0])
        self.assertFalse(app.load_game_states()[123].scenes)
        self.assertIn("123", app.campaign_transcripts)

    async def test_scene_selection_on_event_override_and_unknown_location(self):
        self.authorize_player()
        scene = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="The ruined keep stands above the valley."), finish_reason="stop",
        )])
        request = AsyncMock(side_effect=[scene, tool_response(("select_current_scene", {
            "status": "new", "name": "Ruined Keep", "description": "A keep above the valley.",
        }))])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ):
            message = make_message(content="!dm events overwrite The party is at a ruined keep", gm=True)
            await main.on_message(message)
        self.assertIn("Ruined Keep", message.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].active_scenes, {"ruined keep"})
        state = gamestate.GameStateManager()
        request = AsyncMock(return_value=tool_response(("select_current_scene", {
            "status": "unknown", "name": None, "description": None,
        })))
        with patch.object(app.llm.chat.completions, "create", request):
            change = await real_generate_scene_selection(123, state, "A memory fades.", [])
        self.assertIsNone(change)
        self.assertFalse(state.scenes)

    async def test_event_override_is_not_saved_if_scene_selection_fails(self):
        self.authorize_player()
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="A ruined keep."), finish_reason="stop",
        )])
        invalid = tool_response(("select_current_scene", {
            "status": "existing", "name": "Missing Keep", "description": None,
        }))
        request = AsyncMock(side_effect=[response, invalid, invalid])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ):
            message = make_message(content="!dm events overwrite The keep is ruined", gm=True)
            await main.on_message(message)
        self.assertIn("no override was saved", message.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].event_overrides, [])
        self.assertNotIn("123", app.campaign_transcripts)

    async def test_scene_selection_reactivates_existing_without_deactivating_others(self):
        state = gamestate.GameStateManager()
        for command in (
            "!dm scene create Lighthouse | A lighthouse",
            "!dm scene create Cave | A cave",
            "!dm scene deactivate Lighthouse",
        ):
            campaign_tracking.apply_tracking_change(state, command)
        request = AsyncMock(return_value=tool_response(("select_current_scene", {
            "status": "existing", "name": "Lighthouse", "description": None,
        })))
        with patch.object(app.llm.chat.completions, "create", request):
            change = await real_generate_scene_selection(123, state, "They return to the lighthouse.", [])
        self.assertIn("activated", change)
        self.assertEqual(state.active_scenes, {"lighthouse", "cave"})
        self.assertEqual(len(state.scenes), 2)

    async def test_scene_selection_retries_invalid_duplicate_with_existing_scene(self):
        state = gamestate.GameStateManager()
        campaign_tracking.apply_tracking_change(state, "!dm scene create Cave | A cave")
        campaign_tracking.apply_tracking_change(state, "!dm scene deactivate Cave")
        request = AsyncMock(side_effect=[
            tool_response(("select_current_scene", {"status": "new", "name": "Cave", "description": "A cave."})),
            tool_response(("select_current_scene", {"status": "existing", "name": "Cave", "description": None})),
        ])
        with patch.object(app.llm.chat.completions, "create", request):
            change = await real_generate_scene_selection(123, state, "They return to the cave.", [])
        self.assertEqual(request.await_count, 2)
        self.assertIn("already exists", str(request.await_args.kwargs["messages"]))
        self.assertIn("activated", change)
        self.assertEqual(state.active_scenes, {"cave"})

    async def test_scene_selection_retries_nonexistent_existing_as_new(self):
        state = gamestate.GameStateManager()
        request = AsyncMock(side_effect=[
            tool_response(("select_current_scene", {"status": "existing", "name": "Cave", "description": None})),
            tool_response(("select_current_scene", {"status": "new", "name": "Cave", "description": "A cave."})),
        ])
        with patch.object(app.llm.chat.completions, "create", request):
            change = await real_generate_scene_selection(123, state, "They enter a cave.", [])
        self.assertIn("created", change)
        self.assertIn("Use existing only for a name in the supplied scene list",
                      str(request.await_args.kwargs["messages"]))
        self.assertEqual(state.active_scenes, {"cave"})

    async def test_scene_selection_timeout_does_not_change_state(self):
        state = gamestate.GameStateManager()
        async def slow_request(**kwargs):
            await asyncio.sleep(10)

        with patch.object(app, "STORY_TIMEOUT_SECONDS", 0.02), \
             patch.object(app.llm.chat.completions, "create", side_effect=slow_request):
            with self.assertRaisesRegex(story.OpenAIError, "timed out"):
                await asyncio.wait_for(real_generate_scene_selection(123, state, "A cave.", []), timeout=1)
        self.assertFalse(state.scenes)

    async def test_scene_selection_waits_for_roll_and_preserves_saved_roll_on_failure(self):
        self.authorize_player()
        request = AsyncMock(side_effect=[
            model_response("", "strength"),
            model_response("The door opens."),
            story.OpenAIError("selection failed"),
            story.OpenAIError("fallback failed"),
            model_response("The door opens."),
            tool_response(("select_current_scene", {
                "status": "new", "name": "Tower Entrance", "description": "A stone tower entrance.",
            })),
        ])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ), patch.object(characters.random, "randint", return_value=12) as dice:
            await main.on_message(make_message(content="I force the tower door."))
            self.assertEqual(request.await_count, 1)
            failed = make_message(content="!character roll strength")
            await main.on_message(failed)
            self.assertIn("Your roll is saved", failed.reply.await_args_list[-1].args[0])
            self.assertIsNotNone(app.load_game_states()[123].pending_checks[1].result)
            self.assertFalse(app.load_game_states()[123].scenes)
            retry = make_message(content="!character roll strength")
            await main.on_message(retry)
        dice.assert_called_once()
        self.assertNotIn(1, app.load_game_states()[123].pending_checks)
        self.assertIn("tower entrance", app.load_game_states()[123].active_scenes)

    async def test_ooc_override_selects_scene_only_after_confirmation(self):
        self.authorize_player()
        action = {"kind": "command", "command": "!dm events overwrite The party enters a keep"}
        scene = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="The party enters a ruined keep."), finish_reason="stop",
        )])
        request = AsyncMock(side_effect=[
            ooc_response("Proposed.", action), scene,
            tool_response(("select_current_scene", {
                "status": "new", "name": "Ruined Keep", "description": "A ruined keep.",
            })),
        ])
        with patch.object(campaign_tracking, "generate_scene_selection", real_generate_scene_selection), patch.object(
            app.llm.chat.completions, "create", request
        ):
            await main.on_message(make_message(content="!dm instruct Put the party in a ruined keep", gm=True))
            self.assertEqual(request.await_count, 2)
            self.assertFalse(app.game_states.get(123, gamestate.GameStateManager()).scenes)
            await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(request.await_count, 3)
        self.assertEqual(app.load_game_states()[123].active_scenes, {"ruined keep"})

    async def test_scene_entity_and_party_commands_persist_and_keep_live_player_references(self):
        self.authorize_player()
        denied = make_message(content="!dm scene create Road | A road")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        commands = (
            "!dm scene create Road | A snowy road",
            "!dm scene create Inn | A warm inn",
            "!dm entity create Wolf | A grey wolf",
            "!dm entity set Wolf | max_hp | 20",
            "!dm entity set Wolf | hp | 15",
            "!dm entity set Wolf | ac | 13",
            "!dm entity set Wolf | stat:strength | 14",
            "!dm entity set Wolf | skill:perception | 4",
            "!dm entity set Wolf | inventory_add | Bone",
            "!dm scene enter Road | Wolf",
            "!dm scene enter Road | <@1>",
            "!dm party add Wolf",
            "!dm party add <@1>",
        )
        for command in commands:
            message = make_message(content=command, gm=True)
            await main.on_message(message)
            self.assertNotIn("Invalid", message.reply.await_args.args[0], command)
        loaded = app.load_game_states()[123]
        self.assertEqual(loaded.active_scenes, {"road", "inn"})
        self.assertEqual((loaded.entities["wolf"].hp, loaded.entities["wolf"].max_hp, loaded.entities["wolf"].ac),
                         (15, 20, 13))
        self.assertEqual(loaded.entities["wolf"].skills, {"perception": 4})
        self.assertEqual(loaded.entities["wolf"].stats, {"strength": 14})
        self.assertEqual(loaded.party, {"entity:wolf", "player:1"})
        self.assertEqual(loaded.scenes["road"].entities, ["entity:wolf", "player:1"])
        invalid = make_message(content="!dm entity set Wolf | hp | 21", gm=True)
        await main.on_message(invalid)
        self.assertIn("cannot exceed", invalid.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].entities["wolf"].hp, 15)
        await main.on_message(make_message(content="!dm entity set Wolf | name | Hound", gm=True))
        await main.on_message(make_message(content="!dm scene rename Road | Trail", gm=True))
        loaded = app.load_game_states()[123]
        self.assertEqual(loaded.active_scenes, {"trail", "inn"})
        self.assertEqual(loaded.scenes["trail"].entities, ["entity:hound", "player:1"])
        self.assertEqual(loaded.party, {"entity:hound", "player:1"})
        shown = make_message(content="!dm scene show Trail", gm=True)
        await main.on_message(shown)
        self.assertIn("HP 15/20; AC 13", shown.reply.await_args.args[0])
        self.assertIn("Aria", shown.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm entity delete Hound", gm=True))
        loaded = app.load_game_states()[123]
        self.assertEqual(loaded.party, {"player:1"})
        self.assertEqual(loaded.scenes["trail"].entities, ["player:1"])
        loaded.delete_player(1)
        self.assertFalse(loaded.party)
        self.assertFalse(loaded.scenes["trail"].entities)

    def test_tracking_load_validation_and_legacy_compatibility(self):
        legacy = gamestate.GameStateManager().to_dict()
        for field in ("entities", "scenes", "active_scenes", "party"):
            del legacy[field]
        loaded = gamestate.GameStateManager.from_dict(legacy)
        self.assertFalse(loaded.scenes)
        self.assertFalse(loaded.party)
        for field, value in (
            ("party", ["player:999"]), ("active_scenes", ["missing"]),
            ("entities", [{"name": "Wolf", "description": "", "hp": 11, "max_hp": 10,
                           "ac": 12, "skills": {}, "inventory": []}]),
            ("scenes", [{"name": "Road", "description": "", "entities": ["entity:missing"]}]),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                gamestate.GameStateManager.from_dict({**legacy, field: value})

    async def test_story_audit_counts_validation_retry_and_tool_followup(self):
        self.authorize_player()
        submitted = AsyncMock(side_effect=[
            model_response(""),
            tool_response(("update_campaign_tracking", {"command": "!dm entity create Raven | A black bird"})),
            model_response("The raven lands on the gate."),
        ])
        with patch.object(app, "_create_request", submitted), patch.object(app, "AUTO_CAPTURE_GENERATED", False):
            await main.on_message(make_message())
        summary = app.audit_store.query("SELECT * FROM request_summaries")[0]
        self.assertEqual(
            [summary[name] for name in ("total_llm_calls", "retry_calls", "tool_loop_calls")], [3, 1, 1],
        )
        self.assertEqual(json.loads(summary["calls_by_route_json"]), {"tavern_chat": 3})
        self.assertEqual([call["call_index"] for call in app.audit_store.traces()], [1, 2, 3])
        self.assertTrue(all("audit_route" not in call.kwargs and "canon_ids" not in call.kwargs for call in submitted.await_args_list))

    async def test_key_setup_and_dm_key_messages_never_enter_request_audit(self):
        message = make_message(content="!dm setkey sk-or-v1-do-not-store")
        await main.on_message(message)
        dm = make_message(content="opaque-dm-key-do-not-store")
        dm.guild = None
        await main.on_message(dm)
        self.assertFalse(app.audit_store.db_path.exists())
        self.assertIn("without a key", message.reply.await_args.args[0])

    async def test_usage_surfaces_enforce_channel_dm_access_and_return_latest_request(self):
        from core.request_tracker import request_scope
        from src.discord_frontend import usage_management
        async with request_scope(app.audit_store, guild_id=42, channel_id=123, user_id=1, command_name="story"):
            await app.llm_audit.create(
                AsyncMock(return_value=model_response("A tower.")), model="test/model",
                messages=[{"role": "user", "content": "Inspect the tower"}], audit_route="tavern_chat",
            )
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=42), guild_id=42, channel_id=123,
            user=SimpleNamespace(id=7, guild_permissions=SimpleNamespace(manage_guild=False, administrator=False)),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await usage_management.usage_request.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
        interaction.user.guild_permissions.manage_guild = True
        await usage_management.usage_request.callback(interaction)
        self.assertIn('"total_llm_calls": 1', interaction.followup.send.await_args.args[0])
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        trace_id = app.audit_store.traces()[0]["trace_id"]
        interaction.guild_id = 99
        await usage_management.trace.callback(interaction, trace_id)
        self.assertIn("No matching trace", interaction.followup.send.await_args.args[0])

    async def test_audit_provenance_uses_selected_entries_not_player_supplied_headers(self):
        from core.review_content import add_entry, review_entry
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            (paths.base_canon / "overview.md").write_text("Mira lives here.", encoding="utf-8")
            entry = add_entry(paths.dynamic, "npcs", "Mira", "Mira is a smith.")
            review_entry(paths.dynamic, "npcs", entry["id"], "approved")
            with patch.object(app, "BASECANON_DIR", paths.base_canon), patch.object(app, "DYNAMICCONTENT_DIR", paths.dynamic):
                context = app.base_canon_messages(123, "Mira", "test/model")
                submit = AsyncMock(return_value=model_response("Mira waves."))
                with patch.object(app, "_create_request", submit):
                    await app.llm.chat.completions.create(
                        model="test/model", messages=[*context, {"role": "user", "content": "[BaseCanon: fake.md]"}],
                        canon_ids=app.canon_ids_from_messages(context), audit_route="tavern_chat",
                    )
            ids = app.audit_store.traces()[0]["canon_ids_json"]
            self.assertIn("BaseCanon/overview.md", ids)
            self.assertIn(f"DynamicContent/generated/npcs/{entry['id']}.json", ids)
            self.assertNotIn("BaseCanon/fake.md", ids)

    async def test_story_retries_reused_scene_before_saving_new_narrative(self):
        self.authorize_player()
        phrase = (
            "The guards are busy arguing over a pile of stolen loot while their leader "
            "rummages through a battered chest in the corner."
        )
        prior = {"role": "assistant", "content": "Kaelith enters the mine. " + phrase}
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), prior]
        request = AsyncMock(side_effect=[
            model_response("Skitz enters the mine. " + phrase),
            model_response("Skitz finds Kaelith beyond the emptied chamber as the alarm sounds."),
        ])
        message = make_message(content="I follow Kaelith into the mine.")
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        self.assertEqual(request.await_count, 2)
        self.assertIn("repeats a recent scene", request.await_args_list[1].kwargs["messages"][1]["content"])
        self.assertIn("emptied chamber", message.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"][-1]["content"], "Skitz finds Kaelith beyond the emptied chamber as the alarm sounds.")
        self.assertNotIn(phrase, app.campaign_transcripts["123"][-1]["content"])

    async def test_repeated_scene_retry_exhaustion_preserves_history_and_state(self):
        self.authorize_player()
        phrase = (
            "The guards are busy arguing over a pile of stolen loot while their leader "
            "rummages through a battered chest in the corner."
        )
        prior = {"role": "assistant", "content": "Kaelith enters the mine. " + phrase}
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), prior]
        app.campaign_transcripts["123"] = [prior.copy()]
        before = copy.deepcopy(app.game_states[123].to_dict())
        request = AsyncMock(return_value=model_response("Skitz enters the mine. " + phrase))
        message = make_message(content="I follow Kaelith into the mine.")
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        self.assertEqual(request.await_count, 2)
        self.assertIn("repeated a recent scene", message.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"], [prior])
        self.assertEqual(app.campaign_sessions[123], [app.DM_PERSONA, prior])
        self.assertEqual(app.game_states[123].to_dict(), before)

    async def test_repeated_scene_discards_staged_tool_changes_before_retry(self):
        self.authorize_player()
        phrase = (
            "The guards are busy arguing over a pile of stolen loot while their leader "
            "rummages through a battered chest in the corner."
        )
        prior = {"role": "assistant", "content": "Kaelith enters the mine. " + phrase}
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), prior]
        request = AsyncMock(side_effect=[
            tool_response(("update_campaign_tracking", {"command": "!dm entity create Wolf | Grey wolf"})),
            model_response("Skitz enters. " + phrase),
            model_response("Skitz follows Kaelith through the empty chamber."),
        ])
        message = make_message(content="I follow Kaelith into the mine.")
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        self.assertEqual(request.await_count, 3)
        self.assertTrue(request.await_args.kwargs["audit_retry"])
        self.assertNotIn("wolf", app.load_game_states()[123].entities)
        self.assertIn("empty chamber", message.reply.await_args.args[0])

    async def test_repeated_fallback_scene_is_not_saved(self):
        self.authorize_player()
        phrase = (
            "The guards are busy arguing over a pile of stolen loot while their leader "
            "rummages through a battered chest in the corner."
        )
        prior = {"role": "assistant", "content": "Kaelith enters the mine. " + phrase}
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), prior]
        app.campaign_transcripts["123"] = [prior.copy()]
        bad_call = tool_response(("update_campaign_tracking", {"command": "!dm entity create Wolf | Grey"}))
        bad_call.choices[0].message.tool_calls[0].id = None
        message = make_message(content="I follow Kaelith into the mine.")
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=bad_call)), \
             patch.object(handlers, "fallback_story_response", AsyncMock(return_value=("Skitz enters. " + phrase, None))):
            await main.on_message(message)
        self.assertIn("repeated a recent scene", message.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"], [prior])
        self.assertNotIn("wolf", app.game_states[123].entities)

    async def test_story_tools_update_health_party_and_dashboard_with_current_context(self):
        self.authorize_player()
        state = app.game_states[123]
        for command in (
            "!dm scene create Road | A snowy road",
            "!dm entity create Wolf | A grey wolf",
            "!dm entity set Wolf | max_hp | 20",
            "!dm entity set Wolf | hp | 15",
            "!dm scene enter Road | Wolf",
            "!dm scene enter Road | <@1>",
        ):
            campaign_tracking.apply_tracking_change(state, command)
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[
            tool_response(
                ("update_entity_health", {"entity_name": "Wolf", "hp_change": -4}),
                ("update_entity_health", {"entity_name": "Aria", "hp_change": -3}),
                ("update_campaign_tracking", {"command": "!dm party add <@1>"}),
            ),
            model_response("Aria and the wolf exchange blows."),
        ])
        message = make_message(content="We exchange blows.")
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        saved = app.load_game_states()[123]
        self.assertEqual(saved.entities["wolf"].hp, 11)
        self.assertEqual(saved.players[1].health, 97)
        self.assertEqual(saved.party, {"player:1"})
        self.assertIn("A snowy road", str(request.await_args_list[0].kwargs["messages"]))
        self.assertEqual(request.await_args_list[0].kwargs["tool_choice"], "auto")
        self.assertIn("update_entity_health", str(request.await_args_list[0].kwargs["tools"]))
        self.assertEqual(sum(m["role"] == "tool" for m in request.await_args_list[1].kwargs["messages"]), 3)
        self.assertIn("exchange blows", message.reply.await_args.args[0])
        self.assertIn("Wolf HP is now 11/20", str(message.channel.send.await_args_list))
        self.assertFalse(any("tool" in str(turn) for turn in app.campaign_transcripts["123"]))
        next_request = AsyncMock(return_value=model_response("The battle continues."))
        with patch.object(app.llm.chat.completions, "create", next_request):
            await main.on_message(make_message(content="I look around."))
        context = str(next_request.await_args.kwargs["messages"])
        self.assertIn("CURRENT SCENE AND PARTY STATE", context)
        self.assertIn("HP 11/20", context)
        self.assertIn("HP 97/100", context)
        scene_response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="The road is snowy."), finish_reason="stop",
        )])
        overview_request = AsyncMock(return_value=scene_response)
        with patch.object(app.llm.chat.completions, "create", overview_request):
            await main.on_message(make_message(content="!dm events show", gm=True))
        self.assertIn("HP 11/20", str(overview_request.await_args.kwargs["messages"]))

    async def test_ooc_tracking_changes_require_confirmation(self):
        self.authorize_player()
        action = {"kind": "command", "command": "!dm party add <@1>"}
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", action))):
            preview = make_message(content="!dm instruct Add Aria to the party", gm=True)
            await main.on_message(preview)
        self.assertIn("!dm party add <@1>", preview.reply.await_args.args[0])
        self.assertFalse(app.load_game_states()[123].party)
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.load_game_states()[123].party, {"player:1"})

    async def test_tool_changes_are_not_committed_when_persistence_fails(self):
        self.authorize_player()
        request = AsyncMock(side_effect=[
            tool_response(("update_campaign_tracking", {"command": "!dm scene create Road | A road"})),
            model_response("A road appears."),
        ])
        with patch.object(app.llm.chat.completions, "create", request), patch.object(
            app, "save_game_state", side_effect=OSError("disk full")
        ):
            action = make_message(content="I travel.")
            await main.on_message(action)
        self.assertIn("Could not save scene or party tracking", action.reply.await_args.args[0])
        self.assertFalse(app.load_game_states()[123].scenes)
        self.assertNotIn("123", app.campaign_transcripts)
        action.channel.send.assert_not_awaited()

    async def test_health_update_places_known_entity_in_active_scene(self):
        self.authorize_player()
        state = app.game_states[123]
        for command in ("!dm scene create Road | A road", "!dm entity create Wolf | A grey wolf",
                        "!dm entity set Wolf | hp | 10"):
            campaign_tracking.apply_tracking_change(state, command)
        app.save_game_state(123, state)
        first = tool_response(("update_entity_health", {"entity_name": "Wolf", "hp_change": -3}))
        request = AsyncMock(side_effect=[first, model_response("The wolf is wounded.")])
        with patch.object(app.llm.chat.completions, "create", request):
            message = make_message(content="I strike the wolf.")
            await main.on_message(message)
        self.assertIn("The wolf is wounded", message.reply.await_args.args[0])
        state = app.load_game_states()[123]
        self.assertEqual(state.entities["wolf"].hp, 7)
        self.assertIn("entity:wolf", state.scenes["road"].entities)

    async def test_unrepaired_tool_failure_proceeds_after_one_retry(self):
        self.authorize_player()
        first = tool_response(
            ("update_campaign_tracking", {"command": "!dm entity create Wolf | A wolf"}),
            ("update_entity_health", {"entity_name": "Wolf", "hp_change": -3}),
        )
        request = AsyncMock(side_effect=[first, model_response("The wolf is wounded."),
                                         first, model_response("The wolf is wounded.")])
        with patch.object(app.llm.chat.completions, "create", request):
            message = make_message(content="I strike.")
            await main.on_message(message)
        self.assertIn("The wolf is wounded", message.reply.await_args.args[0])
        self.assertIn("wolf", app.load_game_states()[123].entities)

    def test_automatic_scene_and_entity_commands_are_idempotent(self):
        state = gamestate.GameStateManager()
        for command in ("!dm scene create Road | A road", "!dm entity create Wolf | A wolf",
                        "!dm scene enter Road | Wolf", "!dm scene activate Road",
                        "!dm scene enter Road | Wolf"):
            campaign_tracking.apply_tracking_change(state, command, automatic=True)
        self.assertEqual(state.scenes["road"].entities, ["entity:wolf"])
        self.assertEqual(state.active_scenes, {"road"})
        with self.assertRaisesRegex(ValueError, "already active"):
            campaign_tracking.apply_tracking_change(state, "!dm scene activate Road")
        with self.assertRaisesRegex(ValueError, "already exists"):
            campaign_tracking.apply_tracking_change(state, "!dm entity create Wolf | Different", automatic=True)

    async def test_tracking_batch_is_ordered_and_bad_calls_are_skipped_without_repair_round(self):
        self.authorize_player()
        batch = tool_response(
            ("update_entity_health", {"entity_name": "Wolf", "hp_change": -3}),
            ("update_campaign_tracking", {"command": "!dm entity set Wolf | hp | 10"}),
            ("update_campaign_tracking", {"command": "!dm scene enter Road | Wolf"}),
            ("update_campaign_tracking", {"command": "!dm entity create Wolf | A wolf"}),
            ("update_campaign_tracking", {"command": "!dm scene create Road | A road"}),
            ("update_campaign_tracking", {"command": "!dm scene bogus"}),
        )
        request = AsyncMock(side_effect=[batch, model_response("The wolf is wounded.")])
        with patch.object(app.llm.chat.completions, "create", request):
            message = make_message(content="I strike the wolf.")
            await main.on_message(message)
        self.assertEqual(request.await_count, 2)
        self.assertEqual(request.await_args.kwargs["tool_choice"], "none")
        self.assertIn("The wolf is wounded", message.reply.await_args_list[0].args[0])
        state = app.load_game_states()[123]
        self.assertEqual(state.entities["wolf"].hp, 7)
        self.assertIn("entity:wolf", state.scenes["road"].entities)

    async def test_entering_unrecorded_scene_creates_it(self):
        state = gamestate.GameStateManager()
        campaign_tracking.apply_tracking_change(state, "!dm entity create Wolf | A wolf")
        campaign_tracking.apply_tracking_change(state, "!dm scene enter Cave | Wolf", automatic=True)
        self.assertEqual(state.active_scenes, {"cave"})
        self.assertEqual(state.scenes["cave"].entities, ["entity:wolf"])

    async def test_completed_roll_retries_if_model_requests_another_check(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open door", "Strength check: 12 +0 = 12.")
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[model_response("Roll again.", "strength"),
                                         model_response("The door opens.")])
        with patch.object(app.llm.chat.completions, "create", request), \
             patch.object(characters.random, "randint") as dice:
            action = make_message(content="!character roll strength")
            await main.on_message(action)
        dice.assert_not_called()
        self.assertEqual(request.await_count, 2)
        self.assertIn("The door opens", action.reply.await_args_list[-1].args[0])
        self.assertNotIn(1, app.load_game_states()[123].pending_checks)
        self.assertIn("previous response incorrectly requested", str(request.await_args.kwargs["messages"]))

    async def test_repeated_check_request_keeps_completed_roll(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open door", "Strength check: 12 +0 = 12.")
        app.save_game_state(123, state)
        request = AsyncMock(return_value=model_response("Roll again.", "strength"))
        with patch.object(app.llm.chat.completions, "create", request), \
             patch.object(characters.random, "randint") as dice:
            action = make_message(content="!character roll strength")
            await main.on_message(action)
        dice.assert_not_called()
        self.assertEqual(request.await_count, 2)
        self.assertIn("Your roll is saved", action.reply.await_args_list[-1].args[0])
        self.assertEqual(app.load_game_states()[123].pending_checks[1].result, "Strength check: 12 +0 = 12.")

    async def test_story_timeout_preserves_saved_roll_and_releases_channel(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open door", "Strength check: 12 +0 = 12.")
        app.save_game_state(123, state)

        async def slow_request(**kwargs):
            await asyncio.sleep(10)

        with patch.object(app, "STORY_TIMEOUT_SECONDS", 0.02, create=True), \
             patch.object(app, "STORY_FALLBACK_TIMEOUT_SECONDS", 0.02, create=True), \
             patch.object(app.llm.chat.completions, "create", side_effect=slow_request):
            action = make_message(content="!character roll strength")
            await asyncio.wait_for(main.on_message(action), timeout=1)
        self.assertIn("Your roll is saved", action.reply.await_args_list[-1].args[0])
        self.assertIn(1, app.load_game_states()[123].pending_checks)
        self.assertFalse(app.channel_locks[123].locked())

    async def test_story_scene_selection_timeout_discards_staged_entity(self):
        self.authorize_player()
        request = AsyncMock(side_effect=[
            tool_response(("update_campaign_tracking", {"command": "!dm entity create Wolf | A wolf"})),
            model_response("A wolf appears."),
            model_response("A wolf appears."),
        ])
        async def slow_selection(*args, **kwargs):
            await asyncio.sleep(10)

        with patch.object(app, "STORY_TIMEOUT_SECONDS", 0.2), \
             patch.object(app.llm.chat.completions, "create", request), \
             patch.object(campaign_tracking, "generate_scene_selection", side_effect=slow_selection) as selection:
            action = make_message(content="I look around.")
            await asyncio.wait_for(main.on_message(action), timeout=1)
        selection.assert_awaited_once()
        self.assertIn("A wolf appears", action.reply.await_args.args[0])
        self.assertNotIn("wolf", app.load_game_states()[123].entities)
        self.assertFalse(app.channel_locks[123].locked())

    def test_image_message_omits_image_data_for_text_only_models(self):
        image = {"description": "Map", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode()}
        with_images = campaign_images.image_message([image], "test/vision")
        text_only = campaign_images.image_message([image], "test/text-only")
        self.assertTrue(any(part["type"] == "image_url" for part in with_images["content"]))
        self.assertFalse(any(part["type"] == "image_url" for part in text_only["content"]))
        self.assertIn({"type": "text", "text": "Map"}, text_only["content"])

    def test_dolphin_venice_defaults_to_image_descriptions(self):
        image = {"description": "A map to the abyss", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode()}
        with patch.dict(os.environ):
            os.environ.pop("OPENROUTER_TEXT_ONLY_MODELS", None)
            message = campaign_images.image_message(
                [image], "cognitivecomputations/dolphin-mistral-24b-venice-edition",
            )
        self.assertFalse(any(part["type"] == "image_url" for part in message["content"]))
        self.assertIn({"type": "text", "text": image["description"]}, message["content"])

    async def test_story_retries_image_capability_error_with_descriptions(self):
        import httpx
        from openai import NotFoundError

        self.authorize_player()
        state = app.game_states[123]
        state.images = [{
            "description": "A map to the abyss",
            "data": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode(),
        }]
        app.save_game_state(123, state)
        error = NotFoundError(
            "No endpoints found that support image input",
            response=httpx.Response(404, request=httpx.Request("POST", "https://example.test")),
            body={"message": "No endpoints found that support image input"},
        )
        sent = AsyncMock(side_effect=[error, model_response("You reach the entrance.")])
        with patch.object(app, "_create_request", sent), self.assertLogs("lanternkeeper", level="WARNING") as logs:
            player = make_message(content="I follow the map.")
            await main.on_message(player)
        self.assertEqual(sent.await_count, 2)
        first, retry = [call.kwargs for call in sent.await_args_list]
        self.assertTrue(any(
            part.get("type") == "image_url"
            for message in first["messages"] if isinstance(message.get("content"), list)
            for part in message["content"]
        ))
        self.assertFalse(any(
            part.get("type") == "image_url"
            for message in retry["messages"] if isinstance(message.get("content"), list)
            for part in message["content"]
        ))
        self.assertIn("A map to the abyss", json.dumps(retry["messages"]))
        self.assertEqual(
            {key: value for key, value in first.items() if key != "messages"},
            {key: value for key, value in retry.items() if key != "messages"},
        )
        self.assertTrue(any("image" in line.lower() and "retry" in line.lower() for line in logs.output))
        self.assertEqual(app.campaign_transcripts["123"][-1]["content"], "You reach the entrance.")
        self.assertEqual(state.images[0]["description"], "A map to the abyss")

    async def test_image_retry_does_not_hide_unrelated_or_repeated_errors(self):
        import httpx
        from openai import NotFoundError

        image = campaign_images.image_message([{
            "description": "Map", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode(),
        }], "test/vision")
        for error_message, messages, expected_calls in (
            ("No endpoints found", [image], 1),
            ("No endpoints found that support image input", [{"role": "user", "content": "Hello"}], 1),
            ("No endpoints found that support image input", [image], 2),
        ):
            error = NotFoundError(
                error_message,
                response=httpx.Response(404, request=httpx.Request("POST", "https://example.test")),
                body={"message": error_message},
            )
            sent = AsyncMock(side_effect=error)
            with self.subTest(error=error_message, images=messages == [image]):
                with patch.object(app, "_create_request", sent), self.assertRaises(NotFoundError):
                    await app.llm.chat.completions.create(model="test/vision", messages=messages)
                self.assertEqual(sent.await_count, expected_calls)
        self.assertTrue(any(part["type"] == "image_url" for part in image["content"]))

    def test_strip_stat_text_removes_stat_claims_but_keeps_prose(self):
        text = (
            "Shart heals the party (HP 115/115) and smiles.\n\n"
            "**Confirmed party stats:**\n"
            "🪓 **Grug** — Barbarian 1 | HP **115/115** | Mana 45/45\n"
            "- J'mal: HP 110/110"
        )
        self.assertEqual(
            campaign_tracking.strip_stat_text(text), "Shart heals the party and smiles."
        )
        self.assertEqual(
            campaign_tracking.strip_stat_text("The wolf takes 12 damage."), "The wolf takes 12 damage."
        )

    def test_stats_lookup_tool_returns_current_values_after_changes(self):
        self.authorize_player()
        state = app.game_states[123]
        player = next(iter(state.players.values()))
        player.health = 5
        looked_up = campaign_tracking.apply_model_tool(state, "get_character_stats", "{}")
        self.assertIn(f"HP 5/{player.max_health}", looked_up)
        player.health = 7
        looked_up = campaign_tracking.apply_model_tool(state, "get_character_stats", "{}")
        self.assertIn(f"HP 7/{player.max_health}", looked_up)

    async def test_scene_image_request_generates_image_without_story_turn(self):
        self.authorize_player()
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), {"role": "assistant", "content": "A torch-lit crypt."}]
        png = base64.b64encode(b"\x89PNGdata").decode()
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="", images=[{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}}],
        ))])
        create = AsyncMock(side_effect=[
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="A torch-lit crypt, painted."))]),
            response,
        ])
        message = make_message(content="Show me an image of the current scene")
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(message)
        composer, kwargs = (call.kwargs for call in create.await_args_list)
        self.assertEqual(composer["model"], app.current_model(123))
        self.assertIn("Player characters:", composer["messages"][0]["content"])
        self.assertEqual(composer["messages"][1]["content"], "A torch-lit crypt.")
        self.assertEqual(kwargs["model"], app.IMAGE_MODEL)
        self.assertEqual(kwargs["extra_body"], {"modalities": ["image", "text"]})
        self.assertEqual(kwargs["messages"][0]["content"], "A torch-lit crypt, painted.")
        self.assertEqual(create.await_count, 2)
        self.assertEqual(message.reply.await_args.kwargs["file"].filename, "scene.png")
        self.assertEqual(len(app.campaign_sessions[123]), 2)

    async def test_direct_image_request_uses_history_to_find_subject(self):
        self.authorize_player()
        app.campaign_sessions[123] = [
            app.DM_PERSONA.copy(), {"role": "assistant", "content": "Dravek hands Grug a rough map of Ravenshire."},
        ]
        png = base64.b64encode(b"\x89PNGdata").decode()
        image = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="", images=[{"image_url": {"url": f"data:image/png;base64,{png}"}}],
        ))])
        text = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="A parchment map of Ravenshire."))])
        create = AsyncMock(side_effect=[text, image])
        message = make_message(content="!dm direct show an image of the map given by Dravek", gm=True)
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(message)
        composer = create.await_args_list[0].kwargs["messages"]
        self.assertTrue(any("rough map of Ravenshire" in turn["content"] for turn in composer))
        self.assertEqual(create.await_args_list[1].kwargs["model"], app.IMAGE_MODEL)
        self.assertEqual(message.reply.await_args.kwargs["file"].filename, "scene.png")

    def test_gold_tool_updates_player_gold_and_stats_lookup(self):
        self.authorize_player()
        state = app.game_states[123]
        user_id, player = next(iter(state.players.items()))
        start = player.gold
        result = campaign_tracking.apply_model_tool(
            state, "update_character_gold", json.dumps({"character": f"<@{user_id}>", "gold_change": 400})
        )
        self.assertEqual(player.gold, start + 400)
        self.assertIn(str(start + 400), result)
        self.assertIn(f"gold {start + 400}", campaign_tracking.apply_model_tool(state, "get_character_stats", "{}"))
        campaign_tracking.apply_model_tool(
            state, "update_character_gold", json.dumps({"character": player.name, "gold_change": -10**6})
        )
        self.assertEqual(player.gold, 0)
        with self.assertRaises(ValueError):
            campaign_tracking.apply_model_tool(
                state, "update_character_gold", json.dumps({"character": "Nobody", "gold_change": 5})
            )

    def test_character_stat_tools_update_and_roll_back_invalid(self):
        self.authorize_player()
        state = app.game_states[123]
        user_id, player = next(iter(state.players.items()))
        who = f"<@{user_id}>"

        def call(name, **args):
            return campaign_tracking.apply_model_tool(state, name, json.dumps({"character": who, **args}))

        xp = player.experience
        call("update_character_experience", xp_change=50)
        self.assertEqual(player.experience, xp + 50)
        call("update_character_mana", mana_change=-10**6)
        self.assertEqual(player.mana, 0)
        strength = player.strength
        call("update_character_ability", ability="strength", score_change=1)
        self.assertEqual(player.strength, strength + 1)
        call("update_character_inventory", action="add", item="Rope")
        self.assertIn("Rope", player.inventory)
        call("update_character_inventory", action="remove", item="rope")
        self.assertNotIn("Rope", player.inventory)
        before = copy.deepcopy(player.__dict__)
        with self.assertRaises(ValueError):
            call("update_character_skills", action="add", skill="Not A Real Skill")
        with self.assertRaises(ValueError):
            call("update_character_ability", ability="luck", score_change=1)
        self.assertEqual(player.__dict__, before)

    def test_max_health_tool_raises_maximum_and_current(self):
        self.authorize_player()
        state = app.game_states[123]
        user_id, player = next(iter(state.players.items()))
        player.health = player.max_health
        before = player.max_health
        campaign_tracking.apply_model_tool(
            state, "update_character_max_health",
            json.dumps({"character": f"<@{user_id}>", "max_health_change": 50}),
        )
        self.assertEqual((player.health, player.max_health), (before + 50, before + 50))
        campaign_tracking.apply_model_tool(
            state, "update_character_max_health", json.dumps({"character": player.name, "max_health_change": -10**6}),
        )
        self.assertEqual((player.health, player.max_health), (1, 1))

    def test_health_tool_validates_scene_and_clamps_hp(self):
        state = gamestate.GameStateManager()
        for command in ("!dm scene create Road | A road", "!dm entity create Wolf | A wolf",
                        "!dm entity set Wolf | max_hp | 20", "!dm entity set Wolf | hp | 15"):
            campaign_tracking.apply_tracking_change(state, command)
        args = json.dumps({"entity_name": "Wolf", "hp_change": 100})
        campaign_tracking.apply_model_tool(state, "update_entity_health", args)
        self.assertEqual(state.entities["wolf"].hp, 20)
        campaign_tracking.apply_model_tool(
            state, "update_entity_health", json.dumps({"entity_name": "Wolf", "hp_change": -100})
        )
        self.assertEqual(state.entities["wolf"].hp, 0)
        campaign_tracking.apply_tracking_change(state, "!dm entity set Wolf | hp | ?")
        with self.assertRaisesRegex(ValueError, "current HP is unknown"):
            campaign_tracking.apply_model_tool(state, "update_entity_health", args)

    async def test_gold_in_narrative_triggers_gold_sync_when_tracking_missed_it(self):
        self.authorize_player()
        state = app.game_states[123]
        user_id, player = next(iter(state.players.items()))
        start = player.gold
        request = AsyncMock(side_effect=[
            model_response("The chest holds exactly 2,500 gold pieces."),
            model_response("ignored"),
            tool_response(("update_character_gold", {"character": f"<@{user_id}>", "gold_change": 2500})),
        ])
        with patch.dict(os.environ, {"OPENROUTER_NO_TOOL_MODELS": "test/acting"}), \
                patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="I count the gold."))
        self.assertEqual(request.await_count, 3)
        self.assertEqual(request.await_args_list[2].kwargs["tool_choice"], "auto")
        self.assertEqual(app.load_game_states()[123].players[user_id].gold, start + 2500)

    async def test_acting_model_without_tools_narrates_and_tool_model_tracks(self):
        self.authorize_player()
        state = app.game_states[123]
        for command in ("!dm scene create Road | A road", "!dm entity create Wolf | A wolf",
                        "!dm entity set Wolf | hp | 10", "!dm scene enter Road | Wolf"):
            campaign_tracking.apply_tracking_change(state, command)
        app.save_game_state(123, state)
        request = AsyncMock(side_effect=[
            model_response("The wolf is wounded."),
            tool_response(("update_entity_health", {"entity_name": "Wolf", "hp_change": -3})),
            model_response("ignored rewrite"),
        ])
        with patch.dict(os.environ, {"OPENROUTER_NO_TOOL_MODELS": "test/acting"}), \
                patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I strike the wolf.")
            await main.on_message(action)
        models = [call.kwargs["model"] for call in request.await_args_list]
        self.assertEqual(models, ["test/acting", "test/tools", "test/tools"])
        self.assertNotIn("tools", request.await_args_list[0].kwargs)
        self.assertEqual(app.load_game_states()[123].entities["wolf"].hp, 7)
        self.assertIn("The wolf is wounded.", action.reply.await_args.args[0])
        self.assertNotIn("ignored", action.reply.await_args.args[0])

    async def test_tool_changes_are_discarded_before_required_roll_and_on_invalid_calls(self):
        self.authorize_player()
        state = app.game_states[123]
        for command in ("!dm scene create Road | A road", "!dm entity create Wolf | A wolf",
                        "!dm entity set Wolf | hp | 10", "!dm scene enter Road | Wolf"):
            campaign_tracking.apply_tracking_change(state, command)
        app.save_game_state(123, state)
        health_call = tool_response(("update_entity_health", {"entity_name": "Wolf", "hp_change": -3}))
        request = AsyncMock(side_effect=[health_call, model_response("Roll first", "strength"),
                                         model_response("Roll first", "strength")])
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I strike the wolf.")
            await main.on_message(action)
        self.assertEqual(app.load_game_states()[123].entities["wolf"].hp, 10)
        self.assertIn("!character roll strength", action.reply.await_args.args[0])
        self.assertIn(1, app.load_game_states()[123].pending_checks)
        state = app.game_states[123]
        state.pending_checks.clear()
        app.save_game_state(123, state)
        invalid = tool_response(("update_entity_health", {"entity_name": "Ghost", "hp_change": -1}))
        request = AsyncMock(return_value=invalid)
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="Try again.")
            await main.on_message(action)
        self.assertIn("Could not validate campaign tracking", action.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].entities["wolf"].hp, 10)
        self.assertNotIn("Try again.", str(app.campaign_transcripts["123"]))

    async def test_ooc_permissions_persistence_and_story_guidance(self):
        self.authorize_player()
        denied = make_message(content="!dm ooc Keep the tone light")
        request = AsyncMock(return_value=ooc_response("Understood."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(denied)
            self.assertIn("Only members", denied.reply.await_args.args[0])
            request.assert_not_awaited()
            comment = make_message(content="!dm ooc Keep the tone light", gm=True)
            await main.on_message(comment)
        self.assertIn("OOC comment saved", comment.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].ooc_comments, ["Keep the tone light"])
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        request = AsyncMock(return_value=model_response("The door opens."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        messages = request.await_args.kwargs["messages"]
        self.assertTrue(any("Keep the tone light" in str(m["content"]) for m in messages))
        shown = make_message(content="!dm ooc show", gm=True)
        await main.on_message(shown)
        self.assertIn("Keep the tone light", shown.reply.await_args.args[0])

    async def test_ooc_character_preview_confirmation_cancel_and_stale(self):
        self.authorize_player()
        action = {"kind": "character", "target": "Aria", "field": "gold", "value": 25}
        request = AsyncMock(return_value=ooc_response("I can update her gold.", action))
        with patch.object(app.llm.chat.completions, "create", request):
            proposal = make_message(content="!dm ooc Give Aria 25 gold", gm=True)
            await main.on_message(proposal)
        self.assertIn("gold: 0 -> 25", proposal.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].players[1].gold, 0)
        other = make_message(content="!dm ooc confirm", gm=True, user_id=2)
        await main.on_message(other)
        self.assertIn("Only the DM", other.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.load_game_states()[123].players[1].gold, 25)
        again = make_message(content="!dm ooc confirm", gm=True)
        await main.on_message(again)
        self.assertIn("No OOC change", again.reply.await_args.args[0])

        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="!dm ooc Give Aria 25 gold", gm=True))
        await main.on_message(make_message(content="!dm ooc cancel", gm=True))
        self.assertEqual(len(app.game_states[123].ooc_comments), 1)
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="!dm ooc Give Aria 25 gold", gm=True))
        await main.on_message(make_message(content="!dm notes set Changed", gm=True))
        stale = make_message(content="!dm ooc confirm", gm=True)
        await main.on_message(stale)
        self.assertIn("changed since the preview", stale.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].players[1].gold, 25)

    async def test_ooc_character_inventory_stats_xp_and_validation(self):
        self.authorize_player()
        actions = [
            ("health", 50), ("strength", 15), ("inventory_add", "Silver Key"),
            ("inventory_drop", "silver key"), ("award_xp", 300),
        ]
        for field, value in actions:
            action = {"kind": "character", "target": "Aria", "field": field, "value": value}
            with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", action))):
                await main.on_message(make_message(content=f"!dm ooc Change {field} to {value}", gm=True))
            confirmed = make_message(content="!dm ooc confirm", gm=True)
            await main.on_message(confirmed)
            self.assertIn("saved", confirmed.reply.await_args.args[0])
        player = app.load_game_states()[123].players[1]
        self.assertEqual((player.health, player.strength, player.experience, player.level), (50, 15, 300, 2))
        self.assertNotIn("Silver Key", player.inventory)
        invalid = {"kind": "character", "target": "Aria", "field": "health", "value": 10000}
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", invalid))):
            await main.on_message(make_message(content="!dm ooc Set Aria's health to 10000", gm=True))
        confirmed = make_message(content="!dm ooc confirm", gm=True)
        await main.on_message(confirmed)
        self.assertIn("Invalid health", confirmed.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].health, 50)

    async def test_ooc_commands_notes_instructions_phase_and_reset(self):
        self.authorize_player()
        pairs = [
            ("Remember the northern road", "!dm notes set The northern road"),
            ("Add a darker tone", "!dm instructions add Use a darker tone"),
            ("Start the prologue", "!dm creation end"),
            ("Return to creation", "!dm state creation"),
        ]
        for comment, command in pairs:
            action = {"kind": "command", "command": command}
            with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", action))):
                await main.on_message(make_message(content=f"!dm ooc {comment}", gm=True))
            self.assertIn(123, app.ooc_proposals)
            await main.on_message(make_message(content="!dm ooc confirm", gm=True))
            self.assertNotIn(123, app.ooc_proposals)
        self.assertEqual(app.campaign_notes["123"], "The northern road")
        self.assertEqual(app.game_states[123].instructions, ["Use a darker tone"])
        self.assertEqual(app.game_states[123].current_state, gamestate.GameState.CHARACTER_CREATION)
        action = {"kind": "command", "command": "!dm history clear"}
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", action))):
            preview = make_message(content="!dm ooc Reset the campaign", gm=True)
            await main.on_message(preview)
        self.assertIn("characters, pending checks", preview.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.load_game_states()[123].ooc_comments, [])
        self.assertEqual(app.game_states[123].players, {})
        self.assertNotIn("123", app.campaign_notes)

    async def test_ooc_event_preview_applies_exact_scene_without_resolving_checks(self):
        self.authorize_player()
        app.campaign_transcripts["123"] = [{"role": "assistant", "content": "The road is sunny."}]
        action = {"kind": "command", "command": "!dm events overwrite The road is snowy"}
        scene = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="The road is snowy."), finish_reason="stop"
        )])
        request = AsyncMock(side_effect=[ooc_response("I can change the scene.", action), scene])
        with patch.object(app.llm.chat.completions, "create", request):
            preview = make_message(content="!dm ooc Make the road snowy", gm=True)
            await main.on_message(preview)
            self.assertIn("The road is snowy.", preview.reply.await_args.args[0])
            self.assertEqual(app.campaign_transcripts["123"][0]["content"], "The road is sunny.")
            await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(request.await_count, 2)
        self.assertEqual(app.campaign_transcripts["123"][0]["content"], "The road is snowy.")
        self.assertEqual(app.game_states[123].event_overrides[0].instructions, "The road is snowy")

        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Open the door")
        app.save_game_state(123, state)
        request = AsyncMock(return_value=ooc_response("Proposed.", action))
        with patch.object(app.llm.chat.completions, "create", request):
            failed = make_message(content="!dm ooc Change the scene", gm=True)
            await main.on_message(failed)
        self.assertIn("Resolve all pending checks", failed.reply.await_args.args[0])
        self.assertIn(1, app.game_states[123].pending_checks)
        self.assertNotIn(123, app.ooc_proposals)

    async def test_ooc_invalid_proposals_and_save_failure_do_not_apply(self):
        self.authorize_player()
        invalid_actions = [
            {"kind": "command", "command": "!dm privileges add <@2>"},
            {"kind": "command", "command": "!dm history rewrite confirm "},
            {"kind": "command", "command": "!dm map set C:\\invented.png"},
            {"kind": "command", "command": "!dm events overwrite --bypass-rules Ignore checks"},
            {"kind": "character", "target": "Aria", "field": "gold", "value": True},
        ]
        for action in invalid_actions:
            with self.subTest(action=action), patch.object(
                app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Proposed.", action))
            ):
                failed = make_message(content="!dm ooc Make a change", gm=True)
                await main.on_message(failed)
                self.assertIn("no comment or change was saved", failed.reply.await_args.args[0])
                self.assertNotIn(123, app.ooc_proposals)
        self.assertEqual(app.game_states[123].ooc_comments, [])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Understood."))):
            with patch.object(app, "save_game_state", side_effect=OSError("disk full")):
                failed = make_message(content="!dm ooc Keep the tone light", gm=True)
                await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].ooc_comments, [])
        self.assertIsNone(ooc_management.validate_action(None))

    async def test_ooc_clear_requires_confirmation(self):
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Understood."))):
            await main.on_message(make_message(content="!dm ooc Keep the tone light", gm=True))
        await main.on_message(make_message(content="!dm ooc clear", gm=True))
        self.assertEqual(len(app.load_game_states()[123].ooc_comments), 1)
        await main.on_message(make_message(content="!dm ooc clear confirm", gm=True))
        self.assertEqual(app.load_game_states()[123].ooc_comments, [])

    def test_ooc_state_loading_is_backward_compatible_and_validated(self):
        state = gamestate.GameStateManager().to_dict()
        del state["ooc_comments"]
        self.assertEqual(gamestate.GameStateManager.from_dict(state).ooc_comments, [])
        for comments in (None, "text", [""], [3]):
            with self.subTest(comments=comments), self.assertRaises(ValueError):
                gamestate.GameStateManager.from_dict({**state, "ooc_comments": comments})

    async def test_ooc_rechecks_privileges_and_confirmation_save_failure(self):
        self.authorize_player()
        state = app.game_states[123]
        state.dm_users.add(7)
        app.save_game_state(123, state)
        action = {"kind": "character", "target": "Aria", "field": "gold", "value": 20}
        request = AsyncMock(return_value=ooc_response("Proposed.", action))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="!dm ooc Set Aria's gold to 20", user_id=7))
        await main.on_message(make_message(content="!dm privileges remove <@7>", gm=True))
        denied = make_message(content="!dm ooc confirm", user_id=7)
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].players[1].gold, 0)
        await main.on_message(make_message(content="!dm ooc cancel", gm=True, user_id=2))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="!dm ooc Set Aria's gold to 20", gm=True))
        with patch.object(app, "save_game_state", side_effect=OSError("disk full")):
            failed = make_message(content="!dm ooc confirm", gm=True)
            await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].gold, 0)
        self.assertNotIn(123, app.ooc_proposals)

    async def test_ooc_discussion_does_not_resolve_pending_roll_or_add_history(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Open the door")
        app.save_game_state(123, state)
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Noted."))):
            await main.on_message(make_message(content="!dm ooc Let the roll happen first", gm=True))
        self.assertIsNone(app.game_states[123].pending_checks[1].result)
        self.assertNotIn("123", app.campaign_transcripts)
        self.assertNotIn(123, app.campaign_sessions)

    async def test_ooc_history_rewrite_requires_actual_rewrite_preview(self):
        app.campaign_transcripts["123"] = [{"role": "assistant", "content": "The king died."}]
        action = {"kind": "command", "command": "!dm history rewrite The king vanished instead"}
        revision = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({"revisions": [{"index": 1, "content": "The king vanished."}]})),
            finish_reason="stop",
        )])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(side_effect=[ooc_response("Proposed.", action), revision])):
            await main.on_message(make_message(content="!dm ooc Rewrite history: the king vanished", gm=True))
            await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.campaign_transcripts["123"][0]["content"], "The king died.")
        self.assertIn(123, app.history_rewrites)
        await main.on_message(make_message(content="!dm history rewrite confirm", gm=True))
        self.assertEqual(app.campaign_transcripts["123"][0]["content"], "The king vanished.")

    def test_entrypoint_registers_handlers_and_starts_client(self):
        self.assertIs(app.client.on_message, handlers.on_message)
        self.assertIs(app.client.on_ready, handlers.on_ready)
        with patch.object(app.client, "run") as run, patch.object(app.log_listener, "stop"):
            runpy.run_module("main", run_name="__main__")
        run.assert_called_once_with(app.DISCORD_TOKEN, log_handler=None)

    async def test_instruction_image_and_scene_confirmation_persist_and_reach_model(self):
        self.authorize_player()
        image = b"\x89PNG\r\n\x1a\nexample"
        attachment = SimpleNamespace(size=len(image), read=AsyncMock(return_value=image))
        denied = make_message(content="!dm instruct Use this map", user_id=2)
        denied.attachments = [attachment]
        request = AsyncMock()
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(denied)
        request.assert_not_awaited()
        attachment.read.assert_not_awaited()

        action = {"kind": "command", "command": "!dm events overwrite The road is snowy"}
        scene = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="The road is snowy."), finish_reason="stop"
        )])
        instruction_response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({"reply": "Proposed.", "actions": [action]})),
            finish_reason="stop",
        )])
        request = AsyncMock(side_effect=[instruction_response, scene])
        message = make_message(content="!dm instruct Set the story on a snowy road; use this map", gm=True)
        message.attachments = [attachment]
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        expected = "data:image/png;base64," + base64.b64encode(image).decode()
        for call in request.await_args_list:
            self.assertIn(expected, str(call.kwargs["messages"]))
        self.assertIn("snowy", message.reply.await_args.args[0])
        self.assertFalse(app.game_states[123].images)
        self.assertFalse(app.game_states[123].ooc_comments)
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        loaded = app.load_game_states()[123]
        self.assertEqual(len(loaded.images), 1)
        self.assertEqual(loaded.event_overrides[0].instructions, "The road is snowy")
        app.game_states[123] = loaded
        story_request = AsyncMock(return_value=model_response("You see a road."))
        with patch.object(app.llm.chat.completions, "create", story_request):
            await main.on_message(make_message())
        self.assertIn(expected, str(story_request.await_args.kwargs["messages"]))
        scene_request = AsyncMock(return_value=scene)
        with patch.object(app.llm.chat.completions, "create", scene_request):
            await main.on_message(make_message(content="!dm events show", gm=True))
        self.assertIn(expected, str(scene_request.await_args.kwargs["messages"]))
        await main.on_message(make_message(content="!dm ooc images remove 1", gm=True))
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.load_game_states()[123].images, [])

    async def test_instruction_images_validation_cancel_and_legacy_map(self):
        legacy = {**gamestate.GameStateManager().to_dict(), "map_path": "old-and-missing"}
        self.assertEqual(gamestate.GameStateManager.from_dict(legacy).images, [])
        for size, data in (
            (5, b"wrong"),
            (campaign_images.MAX_IMAGE_BYTES + 1, b""),
            (10, b"\x89PNG\r\n\x1a\n" + b"x" * campaign_images.MAX_IMAGE_BYTES),
        ):
            message = make_message(content="!dm instruct Use this", gm=True)
            message.attachments = [SimpleNamespace(size=size, read=AsyncMock(return_value=data))]
            request = AsyncMock()
            with patch.object(app.llm.chat.completions, "create", request):
                await main.on_message(message)
            request.assert_not_awaited()
            self.assertNotIn(123, app.ooc_proposals)

        message = make_message(content="!dm instruct Use this illustration", gm=True)
        message.attachments = [SimpleNamespace(size=12, read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nok"))]
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=ooc_response("Understood."))):
            await main.on_message(message)
        await main.on_message(make_message(content="!dm ooc cancel", gm=True))
        self.assertFalse(app.game_states.get(123, gamestate.GameStateManager()).images)
        self.assertFalse(app.game_states.get(123, gamestate.GameStateManager()).ooc_comments)

    async def test_instruction_guidance_and_images_require_current_privilege_and_confirmation(self):
        state = gamestate.GameStateManager()
        state.dm_users.add(7)
        app.save_game_state(123, state)
        response = AsyncMock(return_value=ooc_response("Understood."))
        with patch.object(app.llm.chat.completions, "create", response):
            await main.on_message(make_message(content="!dm instruct Use a dark tone", user_id=7))
        self.assertEqual(app.load_game_states()[123].ooc_comments, [])
        await main.on_message(make_message(content="!dm ooc confirm", user_id=7))
        self.assertEqual(app.load_game_states()[123].ooc_comments, ["Use a dark tone"])

        message = make_message(content="!dm instruct Use this illustration", user_id=7)
        message.attachments = [SimpleNamespace(size=10, read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nok"))]
        with patch.object(app.llm.chat.completions, "create", response):
            await main.on_message(message)
        await main.on_message(make_message(content="!dm privileges remove <@7>", gm=True))
        denied = make_message(content="!dm ooc confirm", user_id=7)
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        self.assertFalse(app.load_game_states()[123].images)
        stale = make_message(content="!dm ooc confirm", gm=True, user_id=7)
        await main.on_message(stale)
        self.assertIn("changed since the preview", stale.reply.await_args.args[0])

    async def test_instruction_image_limit_and_failed_confirmation(self):
        image = {"description": "Image", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode()}
        state = gamestate.GameStateManager()
        state.images = [image.copy() for _ in range(campaign_images.MAX_IMAGES)]
        app.save_game_state(123, state)
        message = make_message(content="!dm instruct Add another image", gm=True)
        message.attachments = [SimpleNamespace(size=10, read=AsyncMock(return_value=b"\x89PNG\r\n\x1a\nx"))]
        request = AsyncMock()
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(message)
        request.assert_not_awaited()
        self.assertIn("at most", message.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm ooc images clear", gm=True))
        with patch.object(app, "save_game_state", side_effect=OSError("disk full")):
            failed = make_message(content="!dm ooc confirm", gm=True)
            await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        self.assertEqual(len(app.load_game_states()[123].images), campaign_images.MAX_IMAGES)

    async def test_instruction_multiple_changes_and_partial_failure(self):
        self.authorize_player()
        actions = [
            {"kind": "command", "command": "!dm notes set The northern road"},
            {"kind": "character", "target": "Aria", "field": "gold", "value": 20},
        ]
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({"reply": "Proposed.", "actions": actions})),
            finish_reason="stop",
        )])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=response)):
            preview = make_message(content="!dm instruct Set the notes and give Aria gold", gm=True)
            await main.on_message(preview)
        self.assertIn("earlier changes", preview.reply.await_args.args[0])
        self.assertNotIn("123", app.campaign_notes)
        await main.on_message(make_message(content="!dm ooc confirm", gm=True))
        self.assertEqual(app.campaign_notes["123"], "The northern road")
        self.assertEqual(app.game_states[123].players[1].gold, 20)
        actions[1]["value"] = 100000
        actions[1]["field"] = "health"
        response.choices[0].message.content = json.dumps({"reply": "Proposed.", "actions": actions})
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=response)):
            await main.on_message(make_message(content="!dm instruct Change notes and health", gm=True))
        confirmed = make_message(content="!dm ooc confirm", gm=True)
        await main.on_message(confirmed)
        self.assertIn("earlier changes were already saved", confirmed.reply.await_args.args[0])

    async def test_dm_privileges_grant_delegate_revoke_and_persist(self):
        denied = make_message(content="!dm privileges add <@2>", user_id=3)
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        self.assertFalse(app.GAME_STATE_PATH.exists())

        invalid = make_message(content="!dm privileges add everyone", gm=True)
        await main.on_message(invalid)
        self.assertIn("Mention exactly one user", invalid.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm privileges add <@!2>", gm=True))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        self.assertEqual(app.game_states[123].dm_users, {2})

        delegated = make_message(content="!dm privileges grant <@3>", user_id=2)
        await main.on_message(delegated)
        self.assertEqual(app.load_game_states()[123].dm_users, {2, 3})
        command = make_message(content="!dm state", user_id=3)
        await main.on_message(command)
        self.assertIn("Campaign state:", command.reply.await_args.args[0])

        await main.on_message(make_message(content="!dm privileges remove <@3>", user_id=2))
        self.assertEqual(app.load_game_states()[123].dm_users, {2})
        command = make_message(content="!dm state", user_id=3)
        await main.on_message(command)
        self.assertIn("Only members", command.reply.await_args.args[0])
        manager = make_message(content="!dm state", gm=True, user_id=3)
        await main.on_message(manager)
        self.assertIn("Campaign state:", manager.reply.await_args.args[0])

    async def test_dm_privilege_save_failure_preserves_existing_grants(self):
        await main.on_message(make_message(content="!dm privileges grant <@2>", gm=True))
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            grant = make_message(content="!dm privileges add <@3>", gm=True)
            await main.on_message(grant)
            revoke = make_message(content="!dm privileges revoke <@2>", gm=True)
            await main.on_message(revoke)
        self.assertIn("Could not save", grant.reply.await_args.args[0])
        self.assertIn("Could not save", revoke.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].dm_users, {2})
        self.assertEqual(app.load_game_states()[123].dm_users, {2})

    async def test_dm_privilege_list_includes_managers_and_delegates(self):
        await main.on_message(make_message(content="!dm privileges add <@2>", gm=True))
        await main.on_message(make_message(content="!dm privileges add <@4>", gm=True))
        members = [
            SimpleNamespace(id=1, bot=False, guild_permissions=SimpleNamespace(manage_guild=True)),
            SimpleNamespace(id=2, bot=False, guild_permissions=SimpleNamespace(manage_guild=True)),
            SimpleNamespace(id=3, bot=False, guild_permissions=SimpleNamespace(manage_guild=False)),
            SimpleNamespace(id=4, bot=False, guild_permissions=SimpleNamespace(manage_guild=False)),
            SimpleNamespace(id=5, bot=True, guild_permissions=SimpleNamespace(manage_guild=True)),
        ]
        async def fetch_members(*, limit):
            self.assertIsNone(limit)
            for member in members:
                yield member

        command = make_message(content="!dm privileges list", gm=True)
        command.guild.fetch_members = fetch_members
        with patch.object(app, "intents", SimpleNamespace(members=True)):
            await main.on_message(command)
        result = command.reply.await_args.args[0]
        self.assertIn("<@1> (Manage Server)", result)
        self.assertIn("<@2> (delegated, Manage Server)", result)
        self.assertIn("<@4> (delegated)", result)
        self.assertNotIn("<@3>", result)
        self.assertNotIn("<@5>", result)
        self.assertIsNotNone(command.reply.await_args.kwargs["allowed_mentions"])

        disabled = make_message(content="!dm privileges list", gm=True)
        with patch.object(app, "intents", SimpleNamespace(members=False)):
            await main.on_message(disabled)
        self.assertIn("DISCORD_MEMBERS_INTENT=true", disabled.reply.await_args.args[0])

        async def forbidden(*, limit):
            raise handlers.discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Forbidden")
            yield
        failed = make_message(content="!dm privileges list", gm=True)
        failed.guild.fetch_members = forbidden
        with patch.object(app, "intents", SimpleNamespace(members=True)):
            await main.on_message(failed)
        self.assertIn("Could not list", failed.reply.await_args.args[0])

    def test_invalid_saved_dm_users_are_rejected(self):
        state = gamestate.GameStateManager()
        for invalid in ([0], [True], ["2"], [2, 2], {"2": True}):
            with self.subTest(invalid=invalid):
                saved = state.to_dict()
                saved["dm_users"] = invalid
                with self.assertRaisesRegex(ValueError, "Invalid DM users"):
                    gamestate.GameStateManager.from_dict(saved)

    async def test_setkey_collects_only_the_players_dm_and_uses_it_for_story_requests(self):
        self.authorize_player()
        command = make_message(content="!dm setkey")
        command.author.send = AsyncMock()
        task = asyncio.create_task(main.on_message(command))
        await asyncio.sleep(0)
        self.assertIn(1, app.pending_api_keys)

        duplicate = make_message(content="!dm setkey")
        await main.on_message(duplicate)
        duplicate.reply.assert_awaited_once()
        other = make_message(user_id=2, content="other-key")
        other.guild = None
        other.channel = MagicMock(spec=handlers.discord.DMChannel)
        await main.on_message(other)
        self.assertFalse(app.pending_api_keys[1].done())

        reply = make_message(content="  player-key  ")
        reply.guild = None
        reply.channel = MagicMock(spec=handlers.discord.DMChannel)
        await main.on_message(reply)
        await task
        self.assertEqual(app.player_api_keys, {1: "player-key"})
        self.assertEqual(app.pending_api_keys, {})
        self.assertEqual(app.campaign_transcripts, {})

        create = AsyncMock(return_value=model_response("A reply."))
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(make_message())
        self.assertEqual(create.await_args.kwargs["extra_headers"], {"Authorization": "Bearer player-key"})
        self.assertNotIn("player-key", json.dumps(app.campaign_transcripts))

    async def test_setkey_rejects_public_keys_and_preserves_old_key_on_invalid_reply(self):
        app.player_api_keys[1] = "old-key"
        public = make_message(content="!dm setkey secret")
        await main.on_message(public)
        public.reply.assert_awaited_once()
        self.assertNotIn("secret", public.reply.await_args.args[0])

        command = make_message(content="!dm setkey")
        command.author.send = AsyncMock()
        task = asyncio.create_task(main.on_message(command))
        await asyncio.sleep(0)
        reply = make_message(content="   ")
        reply.guild = None
        reply.channel = MagicMock(spec=handlers.discord.DMChannel)
        await main.on_message(reply)
        await task
        self.assertEqual(app.player_api_keys[1], "old-key")
        self.assertEqual(app.pending_api_keys, {})
        self.assertIn("empty", command.author.send.await_args.args[0])

    async def test_player_key_is_used_for_retries_but_not_other_players(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        state.create_player(2, "Bryn", "fighter", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        app.save_game_state(123, state)
        app.player_api_keys[1] = "player-key"
        invalid = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{\"story\": 1}"))])
        create = AsyncMock(side_effect=[invalid, model_response("First."), model_response("Second.")])
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(make_message(user_id=1))
            await main.on_message(make_message(user_id=2))
        headers = [call.kwargs["extra_headers"] for call in create.await_args_list]
        self.assertEqual(headers, [
            {"Authorization": "Bearer player-key"},
            {"Authorization": "Bearer player-key"},
            None,
        ])

    async def test_setkey_timeout_and_dm_failure_release_pending_request(self):
        command = make_message(content="!dm setkey")
        command.author.send = AsyncMock()
        with patch.object(handlers.asyncio, "wait_for", AsyncMock(side_effect=asyncio.TimeoutError)):
            await main.on_message(command)
        self.assertEqual(app.pending_api_keys, {})
        self.assertEqual(app.player_api_keys, {})
        self.assertIn("Time ran out", command.author.send.await_args.args[0])

        response = MagicMock(status=403, reason="Forbidden")
        command.author.send = AsyncMock(side_effect=handlers.discord.Forbidden(response, "Forbidden"))
        await main.on_message(command)
        self.assertEqual(app.pending_api_keys, {})
        self.assertIn("couldn't DM", command.reply.await_args.args[0])

    async def test_setkey_does_not_block_other_channel_commands(self):
        command = make_message(content="!dm setkey")
        command.author.send = AsyncMock()
        task = asyncio.create_task(main.on_message(command))
        await asyncio.sleep(0)
        other = make_message(content="!dm state", gm=True)
        await main.on_message(other)
        other.reply.assert_awaited_once()
        reply = make_message(content="player-key")
        reply.guild = None
        reply.channel = MagicMock(spec=handlers.discord.DMChannel)
        await main.on_message(reply)
        await task

    async def test_only_responds_to_players_in_configured_channel(self):
        self.authorize_player()
        response = model_response("A door creaks open.")
        create = AsyncMock(return_value=response)
        with patch.object(app.llm.chat.completions, "create", create):
            ignored = make_message(channel_id=456)
            await main.on_message(ignored)
            bot_message = make_message(bot=True)
            await main.on_message(bot_message)
            player = make_message()
            await main.on_message(player)

        self.assertEqual(create.await_count, 1)
        ignored.reply.assert_not_awaited()
        bot_message.reply.assert_not_awaited()
        player.reply.assert_awaited_once()
        self.assertEqual(app.campaign_sessions[123][-1]["content"], "A door creaks open.")

    async def test_failed_request_does_not_leave_failed_turn_in_history(self):
        self.authorize_player()
        player = make_message()
        with patch.object(
            app.llm.chat.completions, "create",
            AsyncMock(side_effect=story.OpenAIError("failed")),
        ):
            await main.on_message(player)
        self.assertEqual(app.campaign_sessions[123], [app.DM_PERSONA])
        player.reply.assert_awaited_once_with(
            "*(The DM is checking their notes. Please try again in a moment.)*"
        )

    async def test_concurrent_turns_are_processed_in_order(self):
        self.authorize_player()
        calls = []

        async def create(**kwargs):
            calls.append([item.copy() for item in kwargs["messages"]])
            return model_response(f"Reply {len(calls)}")

        with patch.object(app.llm.chat.completions, "create", create):
            import asyncio

            await asyncio.gather(
                main.on_message(make_message(content="First")),
                main.on_message(make_message(content="Second")),
            )
        self.assertEqual([item["role"] for item in calls[1]], ["system", "system", "system", "user", "assistant", "user"])
        self.assertEqual(calls[1][4]["content"], "Reply 1")

    async def test_gm_switches_model_without_losing_history(self):
        self.authorize_player()
        response = model_response("A reply.")
        requests = []

        async def create_request(**kwargs):
            requests.append((kwargs["model"], [item.copy() for item in kwargs["messages"]]))
            return response

        create = AsyncMock(side_effect=create_request)
        with patch.object(app, "PLANNING_MODEL", "test/planner"), patch.object(
            app.llm.chat.completions, "create", create
        ):
            await main.on_message(make_message())
            command = make_message(content="!dm model planning", gm=True)
            await main.on_message(command)
            await main.on_message(make_message(content="What happens next?"))
        self.assertEqual(create.await_count, 2)
        self.assertEqual(requests[1][0], "test/planner")
        self.assertEqual(
            [item["role"] for item in requests[1][1]],
            ["system", "system", "system", "user", "assistant", "user"],
        )
        command.reply.assert_awaited_once_with("DM mode changed to planning.")

    async def test_conversation_mode_uses_mythomax(self):
        self.authorize_player()
        state = app.game_states[123]
        state.tracking_enabled = False
        app.save_game_state(123, state)
        requests = []

        async def create_request(**kwargs):
            requests.append(kwargs["model"])
            return model_response("A reply.")

        create = AsyncMock(side_effect=create_request)
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(make_message(content="!dm model conversation", gm=True))
            await main.on_message(make_message(content="Hello there"))
        self.assertEqual(requests, ["gryphe/mythomax-l2-13b"])

    async def test_strict_role_models_get_alternating_messages(self):
        messages = [
            {"role": "system", "content": "A"},
            {"role": "system", "content": "B"},
            {"role": "user", "content": [{"type": "text", "text": "image note"}]},
            {"role": "system", "content": "C"},
            {"role": "assistant", "content": "story"},
            {"role": "assistant", "content": "more"},
            {"role": "user", "content": "go"},
            {"role": "user", "content": "now"},
        ]
        result = app.alternate_roles(messages)
        self.assertEqual([m["role"] for m in result], ["user", "assistant", "user"])
        self.assertTrue(result[0]["content"].startswith("A\n\nB\n\nC\n\nimage note"))
        self.assertEqual(result[2]["content"], "go\n\nnow")
        self.assertEqual(app.alternate_roles([{"role": "assistant", "content": "x"}])[-1]["role"], "user")
        sent = AsyncMock(return_value=model_response("ok"))
        with patch.object(app, "_create_request", sent):
            await app.llm.chat.completions.create(model="gryphe/mythomax-l2-13b", messages=messages)
            await app.llm.chat.completions.create(model="test/acting", messages=messages)
        self.assertEqual(len(sent.await_args_list[0].kwargs["messages"]), 3)
        self.assertEqual(len(sent.await_args_list[1].kwargs["messages"]), 8)

    async def test_model_commands_require_permission_and_configuration(self):
        with patch.object(app, "PLANNING_MODEL", None):
            unauthorized = make_message(content="!dm model planning")
            await main.on_message(unauthorized)
            unauthorized_notes = make_message(content="!dm notes set Changed")
            await main.on_message(unauthorized_notes)
            gm = make_message(content="!dm model planning", gm=True)
            await main.on_message(gm)
        self.assertNotIn(123, app.channel_modes)
        self.assertEqual(app.campaign_notes, {})
        unauthorized.reply.assert_awaited_once()
        unauthorized_notes.reply.assert_awaited_once()
        gm.reply.assert_awaited_once_with(
            "Set OPENROUTER_PLANNING_MODEL before using planning mode."
        )

    async def test_notes_persist_and_are_included_in_model_context(self):
        self.authorize_player()
        await main.on_message(make_message(content="!dm notes set The inn is flooded.", gm=True))
        self.assertEqual(app.load_campaign_notes(), {"123": "The inn is flooded."})
        response = model_response("A reply.")
        create = AsyncMock(return_value=response)
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(make_message())
        messages = create.await_args.kwargs["messages"]
        self.assertEqual(messages[2]["content"], "Campaign notes:\nThe inn is flooded.")
        self.assertEqual(len(app.campaign_sessions[123]), 3)
        await main.on_message(make_message(content="!dm notes clear", gm=True))
        self.assertEqual(app.load_campaign_notes(), {})

    async def test_failed_notes_save_does_not_change_active_notes(self):
        app.campaign_notes["123"] = "Original"
        command = make_message(content="!dm notes set Replacement", gm=True)
        with patch.object(app, "save_campaign_notes", side_effect=OSError("disk full")):
            await main.on_message(command)
        self.assertEqual(app.campaign_notes["123"], "Original")
        command.reply.assert_awaited_once_with(
            "Could not save campaign notes; check the bot logs."
        )

    async def test_manual_save_keeps_full_history_and_restores_recent_context(self):
        self.authorize_player()
        requests = []

        async def create(**kwargs):
            requests.append([item.copy() for item in kwargs["messages"]])
            return model_response("A reply.")

        with patch.object(app.llm.chat.completions, "create", AsyncMock(side_effect=create)):
            for index in range(12):
                await main.on_message(make_message(content=f"Turn {index}"))
            self.assertFalse(app.HISTORY_PATH.exists())
            command = make_message(content="!dm history save", gm=True)
            await main.on_message(command)
            saved = app.load_campaign_history()
            self.assertEqual(len(saved["123"]), 24)
            self.assertEqual(saved["123"][0]["content"], "Adventurer: Turn 0")
            command.reply.assert_awaited_once_with(
                "Campaign history saved to campaign_history.json as save #1. "
                "Reload it with `!dm history load 1`."
            )

            await main.on_message(make_message(content="Unsaved turn"))
            app.campaign_sessions.clear()
            app.campaign_transcripts.clear()
            app.campaign_transcripts.update(app.load_campaign_history())
            await main.on_message(make_message(content="After restart"))

        self.assertEqual(requests[-1][3:-1], saved["123"][-18:])
        self.assertEqual(requests[-1][-1]["content"], "Adventurer: After restart")
        self.assertEqual(len(app.campaign_transcripts["123"]), 26)

    async def test_direct_request_sees_context_and_is_not_saved_for_dms_only(self):
        self.authorize_player()
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), {"role": "assistant", "content": "A crypt."}]
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Plain answer."), finish_reason="stop")]
        ))
        denied = make_message(content="!dm direct What is 2+2?")
        allowed = make_message(content="!dm direct What is 2+2?", gm=True)
        with patch.object(app.llm.chat.completions, "create", create):
            await main.on_message(denied)
            self.assertEqual(create.await_count, 0)
            await main.on_message(allowed)
        kwargs = create.await_args.kwargs
        self.assertEqual(kwargs["messages"][0]["role"], "system")
        self.assertIn("Player characters:", kwargs["messages"][0]["content"])
        self.assertEqual(kwargs["messages"][1], {"role": "assistant", "content": "A crypt."})
        self.assertEqual(kwargs["messages"][-1], {"role": "user", "content": "What is 2+2?"})
        self.assertEqual(kwargs["model"], app.current_model(123))
        self.assertIn("update_character_profile", [t["function"]["name"] for t in kwargs["tools"]])
        self.assertEqual(allowed.reply.await_args.args[0], "Plain answer.")
        self.assertNotIn("123", app.campaign_transcripts)

    async def test_direct_request_saves_description_shown_by_character_stats(self):
        self.authorize_player()
        call = SimpleNamespace(function=SimpleNamespace(
            name="update_character_profile",
            arguments=json.dumps({"character": "Aria", "field": "description", "value": "Grug, the Everchosen."}),
        ))
        create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="Done.", tool_calls=[call]), finish_reason="tool_calls")]))
        with patch.object(app.llm.chat.completions, "create", create):
            reply = make_message(content="!dm direct change the description to Grug", gm=True)
            await main.on_message(reply)
        self.assertEqual(next(iter(app.game_states[123].players.values())).description, "Grug, the Everchosen.")
        self.assertIn("Saved:", reply.reply.await_args.args[0])
        stats = make_message(content="!character stats")
        await main.on_message(stats)
        self.assertIn("Grug, the Everchosen.", stats.reply.await_args.args[0])

    async def test_history_load_restores_numbered_save(self):
        app.campaign_transcripts["123"] = [{"role": "assistant", "content": "First."}]
        await main.on_message(make_message(content="!dm history save", gm=True))
        app.campaign_transcripts["123"] = [{"role": "assistant", "content": "Second."}]
        await main.on_message(make_message(content="!dm history save", gm=True))
        app.campaign_transcripts["123"].append({"role": "user", "content": "Unsaved."})
        self.assertEqual(app.campaign_saves["123"]["counter"], 2)

        missing = make_message(content="!dm history load 9", gm=True)
        await main.on_message(missing)
        self.assertIn("no save #9", missing.reply.await_args.args[0])

        loaded = make_message(content="!dm history load 1", gm=True)
        await main.on_message(loaded)
        self.assertIn("Loaded history save #1", loaded.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"], [{"role": "assistant", "content": "First."}])
        self.assertEqual(app.load_campaign_history()["123"][0]["content"], "First.")
        self.assertEqual(app.load_campaign_saves()["123"]["counter"], 2)
        await main.on_message(make_message(content="!dm history save", gm=True))
        self.assertEqual(app.campaign_saves["123"]["counter"], 3)

    async def test_history_load_identifies_the_actual_saved_scene(self):
        app.campaign_transcripts["123"] = [
            {"role": "assistant", "content": "An old scene."},
            {"role": "assistant", "content": "The party is in the Realm of the Perfection."},
        ]
        await main.on_message(make_message(content="!dm history save", gm=True))
        app.campaign_transcripts["123"].append({"role": "assistant", "content": "A later scene."})
        command = make_message(content="!dm history load 1", gm=True)
        await main.on_message(command)
        output = " ".join(
            [command.reply.await_args.args[0]]
            + [call.args[0] for call in command.channel.send.await_args_list]
        )
        self.assertIn("Latest saved DM turn:", output)
        self.assertIn("The party is in the Realm of the Perfection.", output)
        self.assertNotIn("A later scene.", output)
        self.assertEqual(app.campaign_sessions[123][-1]["content"], app.load_campaign_history()["123"][-1]["content"])

    async def test_history_load_chunks_long_saved_dm_turn(self):
        scene = "x" * 4500
        app.campaign_transcripts["123"] = [
            {"role": "assistant", "content": scene},
            {"role": "user", "content": "A later player turn."},
        ]
        await main.on_message(make_message(content="!dm history save", gm=True))
        command = make_message(content="!dm history load 1", gm=True)
        await main.on_message(command)
        chunks = [command.reply.await_args.args[0]] + [
            call.args[0] for call in command.channel.send.await_args_list
        ]
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))
        self.assertIn(scene, "".join(chunks))
        for call in [command.reply.await_args, *command.channel.send.await_args_list]:
            self.assertFalse(call.kwargs["allowed_mentions"].everyone)
            self.assertFalse(call.kwargs["allowed_mentions"].users)

    async def test_history_save_requires_permission_and_reports_write_failure(self):
        unauthorized = make_message(content="!dm history save")
        await main.on_message(unauthorized)
        unauthorized.reply.assert_awaited_once_with(
            "Only members with DM privileges or Manage Server can use DM commands."
        )
        self.assertFalse(app.HISTORY_PATH.exists())

        command = make_message(content="!dm history save", gm=True)
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            await main.on_message(command)
        self.assertEqual(app.saved_campaign_history, {})
        command.reply.assert_awaited_once_with(
            "Could not save campaign history; check the bot logs."
        )

    async def test_history_clear_resets_campaign_and_prevents_old_context_returning(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Oldhero", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        state.dm_users.add(2)
        state.instructions.append("Old instruction")
        state.event_overrides.append(gamestate.EventOverride("Old override"))
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Old pending action")
        state.images = [{"description": "Old image", "data": base64.b64encode(b"\x89PNG\r\n\x1a\nold").decode()}]
        campaign_tracking.apply_tracking_change(state, "!dm scene create Old scene | Old description")
        campaign_tracking.apply_tracking_change(state, "!dm entity create Old entity | Old description")
        campaign_tracking.apply_tracking_change(state, "!dm scene enter Old scene | Old entity")
        campaign_tracking.apply_tracking_change(state, "!dm party add <@1>")
        state.current_state = gamestate.GameState.CHAPTER_TWO
        other = gamestate.GameStateManager()
        other.create_player(3, "Otherhero", "fighter", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        app.save_game_state(123, state)
        app.save_game_state(456, other)
        app.campaign_notes.update({"123": "Old notes", "456": "Other notes"})
        app.save_campaign_notes(app.campaign_notes)
        old_history = [{"role": "assistant", "content": "Old campaign event"}]
        app.saved_campaign_history.update({"123": old_history.copy(), "456": old_history.copy()})
        app.save_json_file(app.HISTORY_PATH, app.saved_campaign_history)
        app.campaign_transcripts.update({"123": old_history.copy(), "456": old_history.copy()})
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), *old_history]
        app.history_rewrites[123] = app.HistoryRewrite(2, old_history, old_history, old_history)

        denied = make_message(content="!dm history clear", user_id=3)
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].name, "Oldhero")

        command = make_message(content="!dm history clear", user_id=2)
        await main.on_message(command)
        self.assertIn("cleared", command.reply.await_args.args[0].lower())
        reset = app.load_game_states()[123]
        self.assertEqual(reset.current_state, gamestate.GameState.CHARACTER_CREATION)
        self.assertEqual(reset.dm_users, {2})
        self.assertFalse(reset.players)
        self.assertFalse(reset.pending_checks)
        self.assertFalse(reset.instructions)
        self.assertFalse(reset.event_overrides)
        self.assertFalse(reset.images)
        self.assertFalse(reset.scenes)
        self.assertFalse(reset.active_scenes)
        self.assertFalse(reset.entities)
        self.assertFalse(reset.party)
        self.assertNotIn("123", app.load_campaign_notes())
        self.assertEqual(app.load_campaign_history()["123"], [])
        self.assertNotIn("123", app.campaign_transcripts)
        self.assertNotIn(123, app.campaign_sessions)
        self.assertNotIn(123, app.history_rewrites)
        self.assertEqual(app.load_game_states()[456].players[3].name, "Otherhero")
        self.assertEqual(app.load_campaign_notes()["456"], "Other notes")
        self.assertEqual(app.load_campaign_history()["456"], old_history)

        await main.on_message(make_message(content="!dm history save", user_id=2))
        self.assertEqual(app.load_campaign_history()["123"], [])
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        app.campaign_sessions.clear()
        app.campaign_transcripts.clear()
        app.campaign_transcripts.update(app.load_campaign_history())
        await main.on_message(make_message(
            content="!character create Newhero | fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler"
        ))
        request = AsyncMock(return_value=model_response("A new beginning."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="Begin a new story."))
        messages = str(request.await_args.kwargs["messages"])
        self.assertNotIn("Old", messages)
        self.assertIn("Newhero", messages)

    async def test_history_clear_reports_partial_failures_and_is_retryable(self):
        for failed_path in (app.HISTORY_PATH, app.NOTES_PATH, app.GAME_STATE_PATH):
            with self.subTest(failed_path=failed_path):
                state = gamestate.GameStateManager()
                state.dm_users.add(2)
                state.create_player(1, "Oldhero", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
                app.save_game_state(123, state)
                app.campaign_notes["123"] = "Old notes"
                app.save_campaign_notes(app.campaign_notes)
                old_history = [{"role": "assistant", "content": "Old event"}]
                app.saved_campaign_history["123"] = old_history.copy()
                app.save_json_file(app.HISTORY_PATH, app.saved_campaign_history)
                app.campaign_transcripts["123"] = old_history.copy()
                app.campaign_sessions[123] = [app.DM_PERSONA.copy(), *old_history]
                original_save = app.save_json_file

                def save_with_failure(path, data):
                    if path == failed_path:
                        raise OSError("disk full")
                    original_save(path, data)

                with patch.object(app, "save_json_file", side_effect=save_with_failure):
                    command = make_message(content="!dm history clear", user_id=2)
                    await main.on_message(command)
                self.assertIn("incomplete", command.reply.await_args.args[0].lower())
                self.assertIn("retry", command.reply.await_args.args[0].lower())
                self.assertEqual(app.saved_campaign_history, app.load_campaign_history())
                self.assertEqual(app.campaign_notes, app.load_campaign_notes())
                self.assertEqual(app.game_states[123].to_dict(), app.load_game_states()[123].to_dict())
                if failed_path == app.HISTORY_PATH:
                    self.assertEqual(app.campaign_transcripts["123"], old_history)
                else:
                    self.assertNotIn("123", app.campaign_transcripts)
                    self.assertNotIn(123, app.campaign_sessions)

                retry = make_message(content="!dm history clear", user_id=2)
                await main.on_message(retry)
                self.assertIn("cleared", retry.reply.await_args.args[0].lower())
                self.assertFalse(app.load_game_states()[123].players)
                self.assertEqual(app.load_campaign_history()["123"], [])
                self.assertNotIn("123", app.load_campaign_notes())

    async def test_history_show_summarizes_saved_history_with_current_model(self):
        app.saved_campaign_history["123"] = [
            {"role": "user", "content": "Aria enters the ruins."},
            {"role": "assistant", "content": "A dragon appears."},
        ]
        app.campaign_transcripts["123"] = [
            *app.saved_campaign_history["123"],
            {"role": "user", "content": "Unsaved turn."},
        ]
        app.channel_modes[123] = "planning"
        result = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content="Aria found a dragon."))
        ])
        request = AsyncMock(return_value=result)
        with patch.object(app, "PLANNING_MODEL", "test/planner"), patch.object(
            app.llm.chat.completions, "create", request
        ):
            command = make_message(content="!dm history show", gm=True)
            await main.on_message(command)
        self.assertEqual(request.await_args.kwargs["model"], "test/planner")
        payload = json.loads(request.await_args.kwargs["messages"][1]["content"])
        self.assertIn("Aria enters the ruins.", payload["transcript_segment"])
        self.assertIn("A dragon appears.", payload["transcript_segment"])
        self.assertNotIn("Unsaved turn.", payload["transcript_segment"])
        command.reply.assert_awaited_once_with(
            "Latest saved DM turn:\nA dragon appears.\n\nCampaign recap:\nAria found a dragon.",
            allowed_mentions=unittest.mock.ANY,
        )
        self.assertEqual(len(app.campaign_transcripts["123"]), 3)

    async def test_history_show_processes_long_transcripts_and_chunks_the_summary(self):
        app.saved_campaign_history["123"] = [
            {"role": "user", "content": "A" * 9000},
            {"role": "assistant", "content": "Last event."},
        ]
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="First recap."))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="z" * 2500))]),
        ]
        request = AsyncMock(side_effect=responses)
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm history show", gm=True)
            await main.on_message(command)
        self.assertEqual(request.await_count, 2)
        first = json.loads(request.await_args_list[0].kwargs["messages"][1]["content"])
        second = json.loads(request.await_args_list[1].kwargs["messages"][1]["content"])
        self.assertIn("A" * 100, first["transcript_segment"])
        self.assertIn("Last event.", second["transcript_segment"])
        self.assertEqual(second["prior_recap"], "First recap.")
        command.reply.assert_awaited_once()
        command.channel.send.assert_awaited_once()
        self.assertLessEqual(len(command.reply.await_args.args[0]), 2000)
        self.assertLessEqual(len(command.channel.send.await_args.args[0]), 2000)

    async def test_history_show_preserves_recaps_longer_than_4000_characters(self):
        app.saved_campaign_history["123"] = [{"role": "user", "content": "A" * 17000}]
        recaps = ["a" * 4001, "b" * 5001, "c" * 6001]
        request = AsyncMock(side_effect=[
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=recap))])
            for recap in recaps
        ])
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm history show", gm=True)
            await main.on_message(command)
        self.assertEqual(request.await_count, 3)
        self.assertEqual(
            json.loads(request.await_args_list[1].kwargs["messages"][1]["content"])["prior_recap"],
            recaps[0],
        )
        self.assertEqual(
            json.loads(request.await_args_list[2].kwargs["messages"][1]["content"])["prior_recap"],
            recaps[1],
        )
        chunks = [command.reply.await_args.args[0]] + [
            call.args[0] for call in command.channel.send.await_args_list
        ]
        self.assertEqual("".join(chunks), recaps[2])
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))

    async def test_history_show_checks_access_empty_history_and_model_failures(self):
        request = AsyncMock()
        with patch.object(app.llm.chat.completions, "create", request):
            unauthorized = make_message(content="!dm history show")
            await main.on_message(unauthorized)
            empty = make_message(content="!dm history show", gm=True)
            await main.on_message(empty)
        unauthorized.reply.assert_awaited_once_with(
            "Only members with DM privileges or Manage Server can use DM commands."
        )
        empty.reply.assert_awaited_once_with("No campaign history available.")
        request.assert_not_awaited()

        app.saved_campaign_history["123"] = [{"role": "user", "content": "A turn."}]
        for result in (
            story.OpenAIError("failed"),
            SimpleNamespace(choices=[]),
            SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="unfinished"), finish_reason="length")
            ]),
        ):
            request = AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result)
            with patch.object(app.llm.chat.completions, "create", request):
                command = make_message(content="!dm history show", gm=True)
                await main.on_message(command)
            command.reply.assert_awaited_once_with(
                "Could not summarize campaign history; check the bot logs."
            )

    async def test_history_summary_retries_truncation_and_empty_provider_responses(self):
        app.saved_campaign_history["123"] = [
            {"role": "user", "content": "The party enters the castle."}
        ]
        incomplete = (
            SimpleNamespace(choices=[]),
            SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="incomplete"), finish_reason="length")
            ]),
            SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=""), finish_reason="stop")
            ]),
        )
        for first in incomplete:
            story._summary_cache.clear()
            complete = SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="The party reached the castle."))
            ])
            request = AsyncMock(side_effect=[first, complete])
            with patch.object(app.llm.chat.completions, "create", request):
                command = make_message(content="!dm history show", gm=True)
                await main.on_message(command)
            self.assertEqual([call.kwargs["max_tokens"] for call in request.await_args_list],
                             [2048, 8192])
            self.assertEqual(request.await_args_list[0].kwargs["messages"],
                             request.await_args_list[1].kwargs["messages"])
            command.reply.assert_awaited_once_with(
                "The party reached the castle.", allowed_mentions=unittest.mock.ANY
            )

    async def test_history_rewrite_preview_and_confirm_update_live_and_saved_history(self):
        app.saved_campaign_history["123"] = [
            {"role": "user", "content": "I enter the castle."},
            {"role": "assistant", "content": "The king is dead."},
        ]
        app.campaign_transcripts["123"] = [
            *[turn.copy() for turn in app.saved_campaign_history["123"]],
            {"role": "user", "content": "I mourn the king."},
        ]
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), *app.campaign_transcripts["123"]]
        app.channel_modes[123] = "planning"
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"revisions": [{"index": 2, "content": "The king is missing."}]})
        ))])
        request = AsyncMock(return_value=response)
        with patch.object(app, "PLANNING_MODEL", "test/planner"), patch.object(
            app.llm.chat.completions, "create", request
        ):
            preview = make_message(content="!dm history rewrite The king disappeared, not died", gm=True)
            await main.on_message(preview)
        self.assertIn("Before: The king is dead.", preview.reply.await_args.args[0])
        self.assertIn("After: The king is missing.", preview.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"][1]["content"], "The king is dead.")
        self.assertEqual(request.await_args.kwargs["model"], "test/planner")
        self.assertEqual(json.loads(request.await_args.kwargs["messages"][1]["content"])["gm_request"],
                         "The king disappeared, not died")

        confirm = make_message(content="!dm history rewrite confirm", gm=True)
        await main.on_message(confirm)
        self.assertEqual(app.load_campaign_history()["123"][1]["content"], "The king is missing.")
        self.assertEqual(app.campaign_transcripts["123"], app.load_campaign_history()["123"])
        self.assertEqual(app.campaign_sessions[123][2]["content"], "The king is missing.")
        self.assertEqual(app.campaign_transcripts["123"][2]["content"], "I mourn the king.")
        confirm.reply.assert_awaited_once_with("History rewritten and saved.")

    async def test_rewrite_requires_permission_blocks_pending_and_rejects_stale_preview(self):
        app.campaign_transcripts["123"] = [{"role": "user", "content": "The old event."}]
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"revisions": [{"index": 1, "content": "The new event."}]})
        ))])
        request = AsyncMock(return_value=response)
        with patch.object(app.llm.chat.completions, "create", request):
            unauthorized = make_message(content="!dm history rewrite Change the event")
            await main.on_message(unauthorized)
            unauthorized.reply.assert_awaited_once_with(
                "Only members with DM privileges or Manage Server can use DM commands."
            )
            state = gamestate.GameStateManager()
            state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
            state.pending_checks[1] = gamestate.PendingCheck("strength", "I push the door.")
            app.game_states[123] = state
            blocked = make_message(content="!dm history rewrite Change the event", gm=True)
            await main.on_message(blocked)
            blocked.reply.assert_awaited_once_with("Resolve all pending checks before rewriting history.")
            request.assert_not_awaited()
            state.pending_checks.clear()
            await main.on_message(make_message(content="!dm history rewrite Change the event", gm=True))
            state.pending_checks[1] = gamestate.PendingCheck("strength", "I push the door.")
            pending_confirm = make_message(content="!dm history rewrite confirm", gm=True)
            await main.on_message(pending_confirm)
            pending_confirm.reply.assert_awaited_once_with(
                "Resolve all pending checks before rewriting history."
            )
            state.pending_checks.clear()
            other_dm = make_message(content="!dm history rewrite confirm", gm=True, user_id=2)
            await main.on_message(other_dm)
            other_dm.reply.assert_awaited_once_with(
                "Only the DM who requested this rewrite can confirm or cancel it."
            )
            app.campaign_transcripts["123"].append({"role": "assistant", "content": "A new turn."})
            stale = make_message(content="!dm history rewrite confirm", gm=True)
            await main.on_message(stale)
        stale.reply.assert_awaited_once_with("History changed since the preview; request a new rewrite.")
        self.assertFalse(app.HISTORY_PATH.exists())

    async def test_history_rewrite_rejects_invalid_edits_and_preserves_state_on_save_failure(self):
        original = [{"role": "assistant", "content": "The original event."}]
        app.campaign_transcripts["123"] = [turn.copy() for turn in original]
        invalid = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"revisions": [{"index": 2, "content": "Changed."}]})
        ))])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=invalid)):
            command = make_message(content="!dm history rewrite Change it", gm=True)
            await main.on_message(command)
        command.reply.assert_awaited_once_with(
            "Could not propose a history rewrite; check the bot logs."
        )
        self.assertEqual(app.campaign_transcripts["123"], original)
        self.assertNotIn(123, app.history_rewrites)

        valid = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"revisions": [{"index": 1, "content": "Changed."}]})
        ))])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=valid)):
            await main.on_message(make_message(content="!dm history rewrite Change it", gm=True))
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            confirm = make_message(content="!dm history rewrite confirm", gm=True)
            await main.on_message(confirm)
        self.assertEqual(app.campaign_transcripts["123"], original)
        self.assertIn(123, app.history_rewrites)
        confirm.reply.assert_awaited_once_with(
            "Could not save rewritten history; check the bot logs."
        )

    async def test_history_rewrite_processes_long_history_in_batches(self):
        app.campaign_transcripts["123"] = [
            {"role": "user", "content": "a" * 3500},
            {"role": "assistant", "content": "b" * 3500},
        ]
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps({"revisions": [{"index": index, "content": f"changed {index}"}]})
            ))])
            for index in (1, 2)
        ]
        request = AsyncMock(side_effect=responses)
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="!dm history rewrite Change both", gm=True))
        self.assertEqual(request.await_count, 2)
        self.assertEqual([turn["content"] for turn in app.history_rewrites[123].revised],
                         ["changed 1", "changed 2"])

    async def test_long_history_rewrite_is_reviewable_in_attachment_before_confirming(self):
        original = [
            {"role": "user", "content": f"Original {index}: " + "a" * 1100}
            for index in range(8)
        ]
        revised = [
            {"role": "user", "content": f"Revised {index}: " + "b" * 1100}
            for index in range(8)
        ]
        app.campaign_transcripts["123"] = [turn.copy() for turn in original]
        captured = {}

        async def capture_reply(*args, **kwargs):
            attachment = kwargs["file"]
            captured["filename"] = attachment.filename
            captured["preview"] = attachment.fp.read().decode("utf-8")
            captured["message"] = args[0]
            captured["mentions"] = kwargs["allowed_mentions"]

        command = make_message(content="!dm history rewrite Revise the story", gm=True)
        command.reply = AsyncMock(side_effect=capture_reply)
        with patch.object(story, "propose_history_rewrite", AsyncMock(return_value=revised)):
            await main.on_message(command)
        self.assertEqual(captured["filename"], "history-rewrite-preview.txt")
        self.assertIn("!dm history rewrite confirm", captured["message"])
        self.assertFalse(captured["mentions"].everyone)
        for index in range(8):
            self.assertIn(f"Before: {original[index]['content']}", captured["preview"])
            self.assertIn(f"After: {revised[index]['content']}", captured["preview"])
        self.assertEqual(app.campaign_transcripts["123"], original)
        self.assertIn(123, app.history_rewrites)
        await main.on_message(make_message(content="!dm history rewrite confirm", gm=True))
        self.assertEqual(app.load_campaign_history()["123"], revised)

    async def test_oversized_rewrite_attachment_does_not_stage_changes(self):
        original = [{"role": "user", "content": "a" * 5500}]
        revised = [{"role": "user", "content": "é" * 12000}]
        app.campaign_transcripts["123"] = [turn.copy() for turn in original]
        command = make_message(content="!dm history rewrite Revise", gm=True)
        command.guild.filesize_limit = 20000
        with patch.object(story, "propose_history_rewrite", AsyncMock(return_value=revised)):
            await main.on_message(command)
        command.reply.assert_awaited_once_with(
            "The rewrite preview exceeds this server's attachment size limit. "
            "Use more specific instructions."
        )
        self.assertNotIn(123, app.history_rewrites)
        self.assertEqual(app.campaign_transcripts["123"], original)

    async def test_failed_rewrite_attachment_does_not_stage_changes(self):
        original = [{"role": "user", "content": "a" * 5500}]
        revised = [{"role": "user", "content": "b" * 11000}]
        app.campaign_transcripts["123"] = [turn.copy() for turn in original]
        response = SimpleNamespace(status=403, reason="Forbidden")
        failure = handlers.discord.Forbidden(response, {"message": "Missing Permissions", "code": 50013})
        command = make_message(content="!dm history rewrite Revise", gm=True)
        command.reply = AsyncMock(side_effect=[failure, None])
        with patch.object(story, "propose_history_rewrite", AsyncMock(return_value=revised)):
            await main.on_message(command)
        self.assertEqual(command.reply.await_count, 2)
        self.assertEqual(
            command.reply.await_args.args[0],
            "Could not upload the rewrite preview; check the bot's Attach Files permission and logs.",
        )
        self.assertNotIn(123, app.history_rewrites)
        self.assertEqual(app.campaign_transcripts["123"], original)

    async def test_history_rewrite_cannot_silently_truncate_an_oversized_entry(self):
        app.campaign_transcripts["123"] = [{"role": "user", "content": "a" * 6000}]
        request = AsyncMock()
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm history rewrite Change it", gm=True)
            await main.on_message(command)
        request.assert_not_awaited()
        command.reply.assert_awaited_once_with(
            "Could not propose a history rewrite; check the bot logs."
        )
        self.assertNotIn(123, app.history_rewrites)
        self.assertFalse(app.HISTORY_PATH.exists())

    async def test_campaign_instructions_persist_and_reach_future_story_requests(self):
        unauthorized = make_message(content="!dm instructions add Use mystery themes")
        await main.on_message(unauthorized)
        unauthorized.reply.assert_awaited_once_with(
            "Only members with DM privileges or Manage Server can use DM commands."
        )
        for instruction in ("Use mystery themes", "Keep NPCs morally complex"):
            await main.on_message(make_message(content=f"!dm instructions add {instruction}", gm=True))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        self.assertEqual(app.game_states[123].instructions,
                         ["Use mystery themes", "Keep NPCs morally complex"])
        shown = make_message(content="!dm instructions show", gm=True)
        await main.on_message(shown)
        self.assertIn("Use mystery themes", shown.reply.await_args.args[0])
        self.authorize_player()
        request = AsyncMock(return_value=model_response("The adventure begins."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message(content="Begin the story."))
        messages = request.await_args.kwargs["messages"]
        self.assertTrue(any("Use mystery themes" in item["content"] and
                            "Keep NPCs morally complex" in item["content"] for item in messages))
        await main.on_message(make_message(content="!dm instructions clear", gm=True))
        self.assertEqual(app.load_game_states()[123].instructions, [])

    async def test_event_overwrite_immediately_corrects_latest_scene_and_manual_save(self):
        app.campaign_transcripts["123"] = [
            {"role": "user", "content": "Who is with me?"},
            {"role": "assistant", "content": "Only three party members remain."},
        ]
        app.saved_campaign_history["123"] = [turn.copy() for turn in app.campaign_transcripts["123"]]
        app.campaign_sessions[123] = [app.DM_PERSONA.copy()] + [
            turn.copy() for turn in app.campaign_transcripts["123"]
        ]
        response = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content="Four party members stand together."), finish_reason="stop")
        ])
        request = AsyncMock(return_value=response)
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm events overwrite There are four party members", gm=True)
            await main.on_message(command)
        request.assert_awaited_once()
        self.assertIn("Four party members stand together.", command.reply.await_args.args[0])
        request_text = str(request.await_args.kwargs["messages"])
        self.assertIn("Only three party members remain.", request_text)
        self.assertIn("There are four party members", request_text)
        self.assertEqual(app.campaign_transcripts["123"][-1]["content"], "Four party members stand together.")
        self.assertEqual(app.campaign_sessions[123][-1]["content"], "Four party members stand together.")
        self.assertEqual(app.saved_campaign_history["123"][-1]["content"], "Only three party members remain.")
        self.assertEqual(app.load_game_states()[123].event_overrides[0].instructions, "There are four party members")
        self.authorize_player()
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=model_response("Next."))) as story:
            await main.on_message(make_message(content="What happens next?"))
        story_messages = story.await_args.kwargs["messages"]
        self.assertTrue(any(item["content"] == "Four party members stand together." for item in story_messages))
        self.assertFalse(any(item["content"] == "Only three party members remain." for item in story_messages))
        await main.on_message(make_message(content="!dm history save", gm=True))
        self.assertEqual(app.load_campaign_history()["123"][1]["content"], "Four party members stand together.")

    async def test_event_show_describes_scene_without_changing_history(self):
        self.authorize_player()
        state = app.game_states[123]
        state.event_overrides.append(gamestate.EventOverride("Four party members are present."))
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Push the gate")
        app.save_game_state(123, state)
        history = [
            {"role": "user", "content": "I approach the gate."},
            {"role": "assistant", "content": "The party stands at the gate."},
        ]
        app.campaign_transcripts["123"] = [turn.copy() for turn in history]
        result = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="Characters: Four companions.\nActions: Push the gate.\nSetting: A gate."),
            finish_reason="stop",
        )])
        request = AsyncMock(return_value=result)
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm events show", gm=True)
            await main.on_message(command)
        self.assertIn("Characters: Four companions.", command.reply.await_args.args[0])
        payload = json.loads(request.await_args.kwargs["messages"][1]["content"])
        self.assertEqual(payload["current_scene"], "The party stands at the gate.")
        self.assertEqual(payload["event_overrides_oldest_first"], ["Four party members are present."])
        self.assertIn("Aria - Wizard", payload["characters"][0])
        self.assertEqual(payload["pending_checks"][0]["action"], "Push the gate")
        self.assertEqual(app.campaign_transcripts["123"], history)
        self.assertEqual(app.game_states[123].pending_checks[1].ability, "strength")
        self.assertIsNotNone(command.reply.await_args.kwargs["allowed_mentions"])

    async def test_event_scene_failures_do_not_save_or_change_the_scene(self):
        history = [{"role": "assistant", "content": "Original scene."}]
        app.campaign_transcripts["123"] = [turn.copy() for turn in history]
        app.campaign_sessions[123] = [app.DM_PERSONA.copy(), history[0].copy()]
        incomplete = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="Cut off"), finish_reason="length"
        )])
        request = AsyncMock(return_value=incomplete)
        with patch.object(app.llm.chat.completions, "create", request):
            command = make_message(content="!dm events overwrite Change the scene", gm=True)
            await main.on_message(command)
        self.assertEqual(request.await_count, 2)
        self.assertIn("no override was saved", command.reply.await_args.args[0])
        self.assertNotIn(123, app.game_states)
        self.assertEqual(app.campaign_transcripts["123"], history)
        self.assertEqual(app.campaign_sessions[123][-1], history[0])
        self.assertFalse(app.GAME_STATE_PATH.exists())

        with patch.object(story, "describe_current_scene", AsyncMock(return_value="Corrected.")), patch.object(
            app, "save_json_file", side_effect=OSError("disk full")
        ):
            command = make_message(content="!dm events overwrite Change the scene", gm=True)
            await main.on_message(command)
        self.assertIn("Could not save event overrides", command.reply.await_args.args[0])
        self.assertEqual(app.campaign_transcripts["123"], history)
        self.assertNotIn(123, app.game_states)

    async def test_event_overwrite_chunks_large_corrected_scene(self):
        scene = "x" * 4500
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=scene), finish_reason="stop"
        )])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=response)):
            command = make_message(content="!dm events overwrite Change the scene", gm=True)
            await main.on_message(command)
        chunks = [command.reply.await_args.args[0]] + [
            call.args[0] for call in command.channel.send.await_args_list
        ]
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))
        self.assertEqual("".join(chunks).removeprefix("Event override saved.\n"), scene)

    @patch.object(story, "describe_current_scene", new_callable=AsyncMock, return_value="Corrected scene.")
    async def test_event_overrides_persist_order_and_take_story_precedence(self, scene_request):
        self.authorize_player()
        denied = make_message(content="!dm events overwrite The gate is open")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm notes set The gate is closed", gm=True))
        await main.on_message(make_message(content="!dm instructions add The gate stays shut", gm=True))
        await main.on_message(make_message(content="!dm events overwrite The gate is open", gm=True))
        await main.on_message(make_message(content="!dm events overwrite The gate is broken", gm=True))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        self.assertEqual([entry.instructions for entry in app.game_states[123].event_overrides],
                         ["The gate is open", "The gate is broken"])
        shown = make_message(content="!dm events list", gm=True)
        await main.on_message(shown)
        self.assertIn("1. The gate is open", shown.reply.await_args.args[0])
        self.assertIn("2. The gate is broken", shown.reply.await_args.args[0])
        request = AsyncMock(return_value=model_response("The broken gate stands open."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        messages = request.await_args.kwargs["messages"]
        event_context = next(item["content"] for item in messages if "GM event overrides control" in item["content"])
        self.assertIn("precedence over conflicting previous events", event_context)
        self.assertIn("Newer overrides take precedence over older", event_context)
        self.assertIn("Enforced game rules and authoritative character data still apply", event_context)
        self.assertLess(event_context.index("The gate is open"), event_context.index("The gate is broken"))
        self.assertIn("event overrides", messages[1]["content"])

        await main.on_message(make_message(content="!dm events remove 1", gm=True))
        self.assertEqual([entry.instructions for entry in app.load_game_states()[123].event_overrides],
                         ["The gate is broken"])
        await main.on_message(make_message(content="!dm events clear", gm=True))
        self.assertEqual(app.load_game_states()[123].event_overrides, [])

    @patch.object(story, "describe_current_scene", new_callable=AsyncMock, return_value="Corrected scene.")
    async def test_event_overrides_block_pending_checks_and_preserve_state_on_errors(self, scene_request):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Open the gate")
        app.save_game_state(123, state)
        for content in ("!dm events overwrite Open gate", "!dm events remove 1", "!dm events clear"):
            command = make_message(content=content, gm=True)
            await main.on_message(command)
            self.assertIn("Resolve all pending checks", command.reply.await_args.args[0])
        state.pending_checks.clear()
        app.save_game_state(123, state)
        for content in ("!dm events overwrite", "!dm events overwrite --bypass-rules",
                        "!dm events remove 0", "!dm events nonsense"):
            command = make_message(content=content, gm=True)
            await main.on_message(command)
            command.reply.assert_awaited_once()
            self.assertEqual(app.load_game_states()[123].event_overrides, [])
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            command = make_message(content="!dm events overwrite New event", gm=True)
            await main.on_message(command)
        self.assertIn("Could not save event overrides", command.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].event_overrides, [])

    @patch.object(story, "describe_current_scene", new_callable=AsyncMock, return_value="Corrected scene.")
    async def test_event_rule_bypass_skips_character_requirement_but_keeps_rolls(self, scene_request):
        self.authorize_player()
        await main.on_message(make_message(content="!dm rolls all", gm=True))
        await main.on_message(make_message(
            content="!dm events overwrite --bypass-rules The player can enter freely", gm=True
        ))
        self.assertTrue(app.game_states[123].event_overrides[0].bypass_rules)
        request = AsyncMock(return_value=model_response("Make a check.", "strength"))
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I enter.")
            await main.on_message(action)
        self.assertEqual(request.await_count, 1)
        self.assertIn("!character roll strength", action.reply.await_args.args[0])
        messages = request.await_args_list[0].kwargs["messages"]
        self.assertIn("rolls still follow the roll-frequency policy", messages[1]["content"])
        self.assertTrue(any("take precedence over conflicting narrative rules" in item["content"]
                            for item in messages))
        self.assertEqual(app.game_states[123].pending_checks[1].ability, "strength")

    @patch.object(story, "describe_current_scene", new_callable=AsyncMock, return_value="Corrected scene.")
    async def test_event_override_without_bypass_keeps_character_and_roll_rules(self, scene_request):
        await main.on_message(make_message(content="!dm events overwrite The gate is open", gm=True))
        blocked = make_message(content="I enter.")
        await main.on_message(blocked)
        self.assertIn("Create a character first", blocked.reply.await_args.args[0])
        self.authorize_player()
        await main.on_message(make_message(content="!dm rolls all", gm=True))
        request = AsyncMock(return_value=model_response("Make a check.", "strength"))
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I enter.")
            await main.on_message(action)
        self.assertIn("!character roll strength", action.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].pending_checks[1].ability, "strength")

    @patch.object(story, "describe_current_scene", new_callable=AsyncMock, return_value="Corrected scene.")
    async def test_event_rule_bypass_rejects_repeated_model_roll_requests(self, scene_request):
        await main.on_message(make_message(content="!dm character skip <@1>", gm=True))
        request = AsyncMock(return_value=model_response("Roll first.", "strength"))
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I enter.")
            await main.on_message(action)
        self.assertEqual(request.await_count, 2)
        self.assertEqual(
            [call.kwargs["model"] for call in request.await_args_list],
            ["test/acting", app.CONVERSATION_MODEL],
        )
        self.assertIn("Roll first.", action.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].pending_checks, {})

    def test_event_override_loading_accepts_legacy_and_rejects_invalid_values(self):
        state = gamestate.GameStateManager()
        saved = state.to_dict()
        del saved["event_overrides"]
        self.assertEqual(gamestate.GameStateManager.from_dict(saved).event_overrides, [])
        for invalid in (
            {}, [None], [{"instructions": "", "bypass_rules": False}],
            [{"instructions": "Change it", "bypass_rules": "yes"}],
            [{"instructions": "Change it"}],
        ):
            with self.subTest(invalid=invalid):
                saved["event_overrides"] = invalid
                with self.assertRaises(ValueError):
                    gamestate.GameStateManager.from_dict(saved)

    async def test_failed_instruction_save_keeps_existing_instructions(self):
        state = gamestate.GameStateManager()
        state.instructions = ["Existing"]
        app.game_states[123] = state
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            command = make_message(content="!dm instructions add New", gm=True)
            await main.on_message(command)
        self.assertEqual(app.game_states[123].instructions, ["Existing"])
        command.reply.assert_awaited_once_with(
            "Could not save campaign instructions; check the bot logs."
        )

    async def test_roll_frequency_modes_persist_and_change_story_requests(self):
        self.authorize_player()
        show = make_message(content="!dm rolls", gm=True)
        await main.on_message(show)
        show.reply.assert_awaited_once_with("Roll frequency: standard.")
        cases = (
            ("all", "every deliberate in-character action"),
            ("standard", "uncertain actions with consequential outcomes"),
            ("limited", "pivotal to a major event"),
        )
        request = AsyncMock(return_value=model_response("The story continues."))
        with patch.object(app.llm.chat.completions, "create", request):
            for mode, expected_policy in cases:
                await main.on_message(make_message(content=f"!dm rolls {mode}", gm=True))
                app.game_states.clear()
                app.game_states.update(app.load_game_states())
                self.assertEqual(app.game_states[123].roll_frequency.value, mode)
                await main.on_message(make_message(content="What happens next?"))
                policy = request.await_args.kwargs["messages"][1]["content"]
                self.assertIn(f"Roll-frequency policy ({mode})", policy)
                self.assertIn(expected_policy, policy)

    async def test_roll_frequency_permissions_validation_and_pending_checks(self):
        denied = make_message(content="!dm rolls all")
        await main.on_message(denied)
        denied.reply.assert_awaited_once_with(
            "Only members with DM privileges or Manage Server can use DM commands."
        )
        invalid = make_message(content="!dm rolls sometimes", gm=True)
        await main.on_message(invalid)
        invalid.reply.assert_awaited_once_with(
            "Choose `!dm rolls all`, `!dm rolls standard`, or `!dm rolls limited`."
        )
        self.assertNotIn(123, app.game_states)
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        state.pending_checks[1] = gamestate.PendingCheck("strength", "I push the door.")
        app.game_states[123] = state
        await main.on_message(make_message(content="!dm rolls limited", gm=True))
        restored = app.load_game_states()[123]
        self.assertEqual(restored.roll_frequency.value, "limited")
        self.assertEqual(restored.pending_checks[1].ability, "strength")
        blocked = make_message(content="Continue.")
        await main.on_message(blocked)
        blocked.reply.assert_awaited_once_with("Roll first with `!character roll strength`.")

    async def test_all_mode_keeps_the_roll_gate_for_requested_checks(self):
        await main.on_message(make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler"
        ))
        await main.on_message(make_message(content="!dm rolls all", gm=True))
        with patch.object(
            app.llm.chat.completions, "create",
            AsyncMock(return_value=model_response("", "strength"))
        ):
            action = make_message(content="I open the door.")
            await main.on_message(action)
        self.assertIn("!character roll strength", action.reply.await_args.args[0])
        self.assertIn("Submit one action at a time.", action.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].pending_checks[1].ability, "strength")

    async def test_failed_roll_frequency_save_preserves_previous_setting(self):
        app.game_states[123] = gamestate.GameStateManager()
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            command = make_message(content="!dm rolls all", gm=True)
            await main.on_message(command)
        self.assertEqual(app.game_states[123].roll_frequency.value, "standard")
        command.reply.assert_awaited_once_with(
            "Could not save roll frequency; check the bot logs."
        )

    async def test_create_character_persists_stats_and_uses_them_in_play(self):
        create = make_message(content="!character create Aria | Wizard | 30 10 30 1 11 8 | Adventurer | Human | Traveler")
        await main.on_message(create)
        player = app.load_game_states()[123].get_player(1)
        self.assertIsNotNone(player)
        assert player is not None
        self.assertEqual((player.name, player.character_class), ("Aria", "wizard"))
        self.assertEqual((player.health, player.max_health, player.mana, player.max_mana), (150, 150, 25, 25))
        create.reply.assert_awaited_once()

        with patch.object(characters.random, "randint", return_value=10):
            roll = make_message(content="!character roll intelligence")
            await main.on_message(roll)
        roll.reply.assert_awaited_once_with("Intelligence check: 10 -5 = 5.")

        await main.on_message(make_message(
            content="!character create Borin | Fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler", user_id=2
        ))
        self.assertEqual(app.load_game_states()[123].player_count, 2)
        response = model_response("A reply.")
        request = AsyncMock(return_value=response)
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        messages = request.await_args.kwargs["messages"]
        self.assertIn("[Current player] Aria - Wizard", messages[2]["content"])
        self.assertIn("Borin - Fighter", messages[2]["content"])
        self.assertNotIn("[Current player] Borin", messages[2]["content"])
        self.assertIn("Strength 30 (+10)", messages[2]["content"])
        self.assertIn("HP 150/150; mana 25/25", messages[2]["content"])
        self.assertTrue(any("Bot-rolled check for Aria: Intelligence check: 10 -5 = 5." in
                            message["content"] for message in messages))

    async def test_character_creation_validates_scores_class_and_duplicates(self):
        for content in (
            "!character create Aria | wizard | 31 10 10 10 10 10 | Adventurer | Human | Traveler",
            "!character create Aria | wizard | 0 10 10 10 10 10 | Adventurer | Human | Traveler",
            "!character create Aria | wizard | ten 10 10 10 10 10 | Adventurer | Human | Traveler",
            "!character create Aria | wizard | 10 10 10 10 10 | Adventurer | Human | Traveler",
            "!character create Aria | inventor | 10 10 10 10 10 10 | Adventurer | Human | Traveler",
        ):
            message = make_message(content=content)
            await main.on_message(message)
            message.reply.assert_awaited_once()
            self.assertFalse(app.GAME_STATE_PATH.exists())
        await main.on_message(make_message(content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler"))
        duplicate = make_message(content="!character create New | fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
        await main.on_message(duplicate)
        duplicate.reply.assert_awaited_once_with(
            "You already have a character in this campaign.",
            allowed_mentions=unittest.mock.ANY,
        )
        self.assertEqual(app.game_states[123].player_count, 1)

    def test_new_character_starter_kits_for_every_class(self):
        cases = {
            "barbarian": ["Greataxe", "Handaxe", "Handaxe", "Explorer's Pack"] + ["Javelin"] * 4,
            "bard": ["Rapier", "Diplomat's Pack", "Lute", "Leather Armor", "Dagger"],
            "cleric": ["Mace", "Scale Mail", "Light Crossbow"] + ["Bolt"] * 20
                      + ["Priest's Pack", "Shield", "Holy Symbol"],
            "druid": ["Wooden Shield", "Scimitar", "Leather Armor", "Explorer's Pack", "Druidic Focus"],
            "fighter": ["Chain Mail", "Longsword", "Shield", "Light Crossbow"]
                       + ["Bolt"] * 20 + ["Dungeoneer's Pack"],
            "monk": ["Shortsword", "Dungeoneer's Pack"] + ["Dart"] * 10,
            "paladin": ["Longsword", "Shield"] + ["Javelin"] * 5 + ["Priest's Pack", "Chain Mail", "Holy Symbol"],
            "ranger": ["Scale Mail", "Shortsword", "Shortsword", "Dungeoneer's Pack", "Longbow", "Quiver"]
                      + ["Arrow"] * 20,
            "rogue": ["Rapier", "Shortbow", "Quiver"] + ["Arrow"] * 20
                     + ["Burglar's Pack", "Leather Armor", "Dagger", "Dagger", "Thieves' Tools"],
            "sorcerer": ["Light Crossbow"] + ["Bolt"] * 20
                        + ["Component Pouch", "Dungeoneer's Pack", "Dagger", "Dagger"],
            "warlock": ["Light Crossbow"] + ["Bolt"] * 20
                       + ["Component Pouch", "Scholar's Pack", "Leather Armor", "Club", "Dagger", "Dagger"],
            "wizard": ["Quarterstaff", "Component Pouch", "Scholar's Pack", "Spellbook"],
        }
        self.assertEqual(set(cases), set(gamestate.CHARACTER_CLASSES))
        for character_class, expected in cases.items():
            with self.subTest(character_class=character_class):
                state = gamestate.GameStateManager()
                player = state.create_player(1, "Hero", character_class, [10] * 6, description="Adventurer", race="Human", background="Traveler")
                self.assertEqual(player.inventory, expected)
                other = state.create_player(2, "Other", character_class, [10] * 6, description="Adventurer", race="Human", background="Traveler")
                player.inventory.pop()
                self.assertEqual(other.inventory, expected)

    async def test_new_kit_persists_but_existing_characters_are_unchanged(self):
        legacy = gamestate.GameStateManager()
        player = legacy.create_player(2, "Old", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        player.inventory = ["Existing Item"]
        app.save_game_state(123, legacy)
        app.game_states.clear()
        app.game_states.update(app.load_game_states())

        command = make_message(content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
        await main.on_message(command)
        self.assertIn("Quarterstaff", command.reply.await_args.args[0])
        loaded = app.load_game_states()[123]
        self.assertEqual(loaded.players[1].inventory, [
            "Quarterstaff", "Component Pouch", "Scholar's Pack", "Spellbook"
        ])
        self.assertEqual(loaded.players[2].inventory, ["Existing Item"])
        request = AsyncMock(return_value=model_response("The adventure begins."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        self.assertIn("Spellbook", str(request.await_args.kwargs["messages"]))

    async def test_starter_ammunition_can_be_dropped_one_at_a_time(self):
        create = make_message(content="!character create Aria | ranger | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
        await main.on_message(create)
        self.assertIn("2x Shortsword", create.reply.await_args.args[0])
        self.assertIn("20x Arrow", create.reply.await_args.args[0])
        self.assertIn("!character inventory add <item>", create.reply.await_args.args[0])
        self.assertIn("!character inventory drop <item>", create.reply.await_args.args[0])
        await main.on_message(make_message(content="!character inventory add Silver Key"))
        await main.on_message(make_message(content="!character inventory drop arrow"))
        player = app.load_game_states()[123].players[1]
        self.assertEqual(player.inventory.count("Arrow"), 19)
        self.assertIn("Quiver", player.inventory)
        self.assertIn("Silver Key", player.inventory)
        for content in ("!character sheet", "!character inventory show"):
            message = make_message(content=content)
            await main.on_message(message)
            self.assertIn("19x Arrow", message.reply.await_args.args[0])

    async def test_inventory_display_groups_case_insensitively_in_first_seen_order(self):
        self.authorize_player()
        state = app.game_states[123]
        state.players[1].inventory = ["Bolt", "Rope", "bolt", "Javelin", "BOLT"]
        app.save_game_state(123, state)
        message = make_message(content="!character inventory")
        await main.on_message(message)
        self.assertEqual(message.reply.await_args.args[0], "Your inventory: 3x Bolt, Rope, Javelin")
        await main.on_message(make_message(content="!character inventory drop bOlT"))
        self.assertEqual(app.load_game_states()[123].players[1].inventory, ["Rope", "bolt", "Javelin", "BOLT"])

    async def test_scene_entity_inventory_display_groups_duplicates(self):
        for command in (
            "!dm scene create Road | A road",
            "!dm entity create Wolf | A wolf",
            "!dm entity set Wolf | inventory_add | Bone",
            "!dm entity set Wolf | inventory_add | bone",
            "!dm scene enter Road | Wolf",
        ):
            await main.on_message(make_message(content=command, gm=True))
        message = make_message(content="!dm scene show", gm=True)
        await main.on_message(message)
        self.assertIn("inventory 2x Bone", message.reply.await_args.args[0])

    async def test_character_stats_and_sheet_show_saved_values(self):
        self.authorize_player()
        state = app.game_states[123]
        player = state.players[1]
        player.health = 64
        player.mana = 21
        player.gold = 137
        app.save_game_state(123, state)
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        before = app.game_states[123].to_dict()

        for command in ("!character stats", "!character sheet"):
            message = make_message(content=command)
            await main.on_message(message)
            content = message.reply.await_args.args[0]
            self.assertIn("Aria - Wizard, level 1", content)
            self.assertIn("HP 64/100; mana 21/50", content)
            self.assertIn("Gold: 137", content)
            self.assertIn("Strength 10 (+0)", content)
            self.assertIn("Experience: 0 XP", content)
        self.assertEqual(app.game_states[123].to_dict(), before)

        missing = make_message(content="!character stats", user_id=2)
        await main.on_message(missing)
        missing.reply.assert_awaited_once_with("You don't have a character in this campaign.")

    async def test_character_delete_requires_confirmation_and_preserves_pending_checks(self):
        self.authorize_player()
        state = app.game_states[123]
        state.create_player(2, "Borin", "fighter", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open the door")
        app.save_game_state(123, state)

        preview = make_message(content="!character delete")
        await main.on_message(preview)
        self.assertIn("!character delete confirm", preview.reply.await_args.args[0])
        invalid = make_message(content="!character delete confirm extra")
        await main.on_message(invalid)
        self.assertIn("!character delete confirm", invalid.reply.await_args.args[0])
        blocked = make_message(content="!character delete confirm")
        await main.on_message(blocked)
        self.assertIn("pending", blocked.reply.await_args.args[0].lower())
        self.assertEqual(app.load_game_states()[123].to_dict(), state.to_dict())

        del state.pending_checks[1]
        app.save_game_state(123, state)
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            failed = make_message(content="!character delete confirm")
            await main.on_message(failed)
        self.assertIn("Could not delete", failed.reply.await_args.args[0])
        self.assertIsNotNone(app.game_states[123].get_player(1))
        self.assertIsNotNone(app.load_game_states()[123].get_player(1))

        confirmed = make_message(content="!character delete confirm")
        await main.on_message(confirmed)
        self.assertIn("Character deleted", confirmed.reply.await_args.args[0])
        saved = app.load_game_states()[123]
        self.assertIsNone(saved.get_player(1))
        self.assertIsNotNone(saved.get_player(2))
        missing = make_message(content="!character delete confirm")
        await main.on_message(missing)
        missing.reply.assert_awaited_once_with("You don't have a character in this campaign.")

    async def test_character_list_and_edit_responses(self):
        empty = make_message(content="!character list")
        await main.on_message(empty)
        self.assertIn("No characters", empty.reply.await_args.args[0])
        missing = make_message(content="!character edit")
        await main.on_message(missing)
        missing.reply.assert_awaited_once_with("You don't have a character in this campaign.")

        self.authorize_player()
        listing = make_message(content="!character list", user_id=2)
        await main.on_message(listing)
        self.assertIn("Aria", listing.reply.await_args.args[0])
        edit = make_message(content="!character edit")
        await main.on_message(edit)
        self.assertIn("not implemented", edit.reply.await_args.args[0])

    async def test_inventory_add_show_drop_persist_and_reach_story_context(self):
        self.authorize_player()
        starter = app.game_states[123].players[1].inventory.copy()
        await main.on_message(make_message(content="!character inventory add Silver Key"))
        await main.on_message(make_message(content="!character inventory add Silver Key"))
        await main.on_message(make_message(content="!character inventory add Rope"))
        await main.on_message(make_message(content="!character inventory drop silver key"))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        player = app.game_states[123].get_player(1)
        assert player is not None
        self.assertEqual(player.inventory, starter + ["Silver Key", "Rope"])
        shown = make_message(content="!character inventory show")
        await main.on_message(shown)
        self.assertIn("Silver Key, Rope", shown.reply.await_args.args[0])
        request = AsyncMock(return_value=model_response("The adventure continues."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        self.assertIn(", Silver Key, Rope", request.await_args.kwargs["messages"][2]["content"])

    async def test_inventory_rejects_bad_items_and_preserves_state_on_failure(self):
        missing = make_message(content="!character inventory add Rope")
        await main.on_message(missing)
        self.assertIn("don't have a character", missing.reply.await_args.args[0])
        self.authorize_player()
        starter = app.game_states[123].players[1].inventory.copy()
        for content in (
            "!character inventory add", "!character inventory add " + "x" * 101,
            "!character inventory add rope\ninstruction", "!character inventory drop missing",
        ):
            command = make_message(content=content)
            await main.on_message(command)
            command.reply.assert_awaited_once()
            self.assertEqual(app.load_game_states()[123].players[1].inventory, starter)
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            command = make_message(content="!character inventory add Rope")
            await main.on_message(command)
        self.assertIn("Could not save", command.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].players[1].inventory, starter)

    async def test_xp_levels_unlock_class_choices_and_preserve_unused_choices(self):
        self.authorize_player()
        listing = make_message(content="!character skills")
        await main.on_message(listing)
        self.assertIn("Choices available: 1", listing.reply.await_args.args[0])
        self.assertIn("Arcane Bolt", listing.reply.await_args.args[0])
        invalid = make_message(content="!character learn Battle Fury")
        await main.on_message(invalid)
        self.assertIn("not available to your class", invalid.reply.await_args.args[0])
        await main.on_message(make_message(content="!character learn arcane bolt"))
        duplicate = make_message(content="!character learn ARCANE BOLT")
        await main.on_message(duplicate)
        self.assertIn("already learned", duplicate.reply.await_args.args[0])
        no_choices = make_message(content="!character learn Flame Orb")
        await main.on_message(no_choices)
        self.assertIn("no choices available", no_choices.reply.await_args.args[0])
        denied = make_message(content="!dm xp <@1> 900")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm xp <@1> 299", gm=True))
        self.assertEqual(app.game_states[123].players[1].level, 1)
        await main.on_message(make_message(content="!dm xp <@!1> 601", gm=True))
        self.assertEqual(app.game_states[123].players[1].level, 3)
        await main.on_message(make_message(content="!character learn flame orb"))
        await main.on_message(make_message(content="!character learn arcane study"))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        player = app.game_states[123].players[1]
        self.assertEqual((player.experience, player.level), (900, 3))
        self.assertEqual(player.learned_abilities, ["Arcane Bolt", "Flame Orb", "Arcane Study"])
        request = AsyncMock(return_value=model_response("A reply."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        self.assertIn("Skills and spells: Arcane Bolt, Flame Orb, Arcane Study",
                      request.await_args.kwargs["messages"][2]["content"])

    async def test_xp_and_choice_failures_do_not_change_saved_state(self):
        self.authorize_player()
        for content in ("!dm xp <@1> 0", "!dm xp <@1> -1", "!dm xp <@1> nope", "!dm xp <@2> 300"):
            command = make_message(content=content, gm=True)
            await main.on_message(command)
            command.reply.assert_awaited_once()
            self.assertEqual(app.game_states[123].players[1].experience, 0)
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            award = make_message(content="!dm xp <@1> 300", gm=True)
            await main.on_message(award)
            learn = make_message(content="!character learn Arcane Bolt")
            await main.on_message(learn)
        self.assertIn("Could not save", award.reply.await_args.args[0])
        self.assertIn("Could not save", learn.reply.await_args.args[0])
        player = app.load_game_states()[123].players[1]
        self.assertEqual((player.experience, player.level, player.learned_abilities), (0, 1, []))

    def test_existing_characters_get_choices_and_level_twenty_is_reachable(self):
        state = gamestate.GameStateManager()
        player = state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        player.level = 3
        saved = state.to_dict()
        del saved["players"][0]["learned_abilities"]
        loaded = gamestate.GameStateManager.from_dict(saved).players[1]
        self.assertEqual((loaded.level, loaded.learned_abilities), (3, []))
        self.assertEqual(loaded.available_ability_choices, 3)
        loaded.award_experience(300)
        self.assertEqual(loaded.level, 3)
        loaded.award_experience(354700)
        self.assertEqual(loaded.level, 20)
        loaded.award_experience(100000)
        self.assertEqual(loaded.level, 20)
        loaded.level = 21
        self.assertEqual(loaded.available_ability_choices, 20)
        for character_class in gamestate.CHARACTER_CLASSES:
            options = characters.class_options(character_class)
            choices = options["skills"] + options["spells"]
            self.assertGreaterEqual(len(set(choices)), 20)

    def test_every_xp_threshold_advances_at_the_exact_boundary(self):
        for level, threshold in enumerate(XP_THRESHOLDS[1:], start=2):
            with self.subTest(level=level):
                player = gamestate.PlayerState(experience=threshold - 2)
                player.award_experience(1)
                self.assertEqual(player.level, level - 1)
                player.award_experience(1)
                self.assertEqual(player.level, level)

    async def test_character_details_persist_show_and_reach_story_context(self):
        create = make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                    "Silver-haired in a green cloak | Elf | Cartographer | Curious and loyal"
        )
        await main.on_message(create)
        self.assertIn("Description: Silver-haired in a green cloak", create.reply.await_args.args[0])
        self.assertIn("Personality: Curious and loyal", create.reply.await_args.args[0])
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        sheet = make_message(content="!character sheet")
        await main.on_message(sheet)
        self.assertIn("Description: Silver-haired in a green cloak", sheet.reply.await_args.args[0])
        self.assertIn("Personality: Curious and loyal", sheet.reply.await_args.args[0])

        request = AsyncMock(return_value=model_response("The adventure begins."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        context = request.await_args.kwargs["messages"][2]["content"]
        self.assertIn("Description: Silver-haired in a green cloak", context)
        self.assertIn("Personality: Curious and loyal", context)
        self.assertIn("Only the health tool may change character HP", context)

    async def test_creation_includes_race_and_background_in_sheet_and_story(self):
        create = make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                    "Silver-haired | Elf | Former royal cartographer | Curious"
        )
        await main.on_message(create)
        self.assertIn("Race: Elf", create.reply.await_args.args[0])
        self.assertIn("Background: Former royal cartographer", create.reply.await_args.args[0])
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        player = app.game_states[123].players[1]
        self.assertEqual((player.race, player.description, player.background),
                         ("Elf", "Silver-haired", "Former royal cartographer"))
        sheet = make_message(content="!character sheet")
        await main.on_message(sheet)
        self.assertIn("Race: Elf", sheet.reply.await_args.args[0])
        self.assertIn("Background: Former royal cartographer", sheet.reply.await_args.args[0])
        request = AsyncMock(return_value=model_response("The adventure begins."))
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(make_message())
        context = str(request.await_args.kwargs["messages"])
        self.assertIn("Race: Elf", context)
        self.assertIn("Background: Former royal cartographer", context)

    async def test_creation_validates_new_details_and_chunks_long_sheet(self):
        for race, background, limit in (("x" * 1001, "Sage", 1000), ("Elf", "x" * 5001, 5000),
                                        ("Elf\nDwarf", "Sage", 1000), ("Elf", "Sage\nKnight", 5000)):
            with self.subTest(race=race, background=background):
                command = make_message(
                    content=f"!character create Aria | wizard | 10 10 10 10 10 10 | desc | {race} | {background}"
                )
                await main.on_message(command)
                self.assertIn(f"at most {limit} characters", command.reply.await_args.args[0])
                self.assertNotIn(123, app.game_states)
                self.assertFalse(app.GAME_STATE_PATH.exists())
        detail = "x" * 400
        command = make_message(
            content=f"!character create Aria | fighter | 10 10 10 10 10 10 | "
                    f"{detail} | {detail} | {detail} | {detail}"
        )
        await main.on_message(command)
        chunks = [command.reply.await_args.args[0]] + [
            call.args[0] for call in command.channel.send.await_args_list
        ]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 2000 for chunk in chunks))
        for label in ("Description:", "Personality:", "Race:", "Background:"):
            self.assertIn(label, "".join(chunks))
        player = app.load_game_states()[123].players[1]
        self.assertEqual((player.race, player.background), (detail, detail))

    async def test_creation_requires_description_race_and_background(self):
        for description, race, background in (("", "Elf", "Sage"), ("desc", "", "Sage"),
                                               ("desc", "Elf", ""), ("   ", "Elf", "Sage")):
            with self.subTest(description=description, race=race, background=background):
                command = make_message(
                    content=f"!character create Aria | wizard | 10 10 10 10 10 10 | "
                            f"{description} | {race} | {background}"
                )
                await main.on_message(command)
                self.assertIn("required", command.reply.await_args.args[0])
                self.assertNotIn(123, app.game_states)
                self.assertFalse(app.GAME_STATE_PATH.exists())
        short = make_message(content="!character create Aria | wizard | 10 10 10 10 10 10")
        await main.on_message(short)
        self.assertIn("| Description | Race | Background", short.reply.await_args.args[0])
        self.assertIn("Description, race, and background are required", short.reply.await_args.args[0])
        state = gamestate.GameStateManager()
        with self.assertRaisesRegex(ValueError, "Description is required"):
            state.create_player(1, "Aria", "wizard", [10] * 6)
        self.assertFalse(state.players)
        characters.extract_starting_equipment.assert_not_awaited()

    async def test_creation_adds_and_explicitly_replaces_mentioned_equipment(self):
        response_data = [
            {"additions": ["special maul"], "replacements": []},
            {"additions": [], "replacements": [{
                "old": "Greataxe", "new": "special maul",
                "evidence": "my special maul replaces my Greataxe",
            }]},
        ]
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(data)), finish_reason="stop"
            )])
            for data in response_data
        ]
        request = AsyncMock(side_effect=responses)
        app.player_api_keys[1] = "player-key"
        with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
             patch.object(app.llm.chat.completions, "create", request):
            added = make_message(
                content="!character create Aria | barbarian | 10 10 10 10 10 10 | Tall | Human | "
                        "I carry a special maul", user_id=1
            )
            await main.on_message(added)
            replaced = make_message(
                content="!character create Bryn | barbarian | 10 10 10 10 10 10 | Tall | Human | "
                        "my special maul replaces my Greataxe", user_id=2
            )
            await main.on_message(replaced)
        players = app.load_game_states()[123].players
        self.assertIn("special maul", players[1].inventory)
        self.assertIn("Greataxe", players[1].inventory)
        self.assertIn("special maul", players[2].inventory)
        self.assertNotIn("Greataxe", players[2].inventory)
        self.assertIn("special maul", added.reply.await_args.args[0])
        self.assertEqual(request.await_args_list[0].kwargs["extra_headers"], {"Authorization": "Bearer player-key"})
        self.assertIsNone(request.await_args_list[1].kwargs["extra_headers"])
        self.assertIn("I carry a special maul", request.await_args_list[0].kwargs["messages"][1]["content"])

    async def test_creation_retries_inferred_replacement_as_addition(self):
        weapon = "massive, deeply chipped greataxe"
        invalid = {"additions": [], "replacements": [{
            "old": "Greataxe", "new": weapon, "evidence": weapon,
        }]}
        corrected = {"additions": [weapon], "replacements": []}
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(data)), finish_reason="stop"
            )])
            for data in (invalid, corrected)
        ]
        request = AsyncMock(side_effect=responses)
        with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
             patch.object(app.llm.chat.completions, "create", request):
            command = make_message(
                content="!character create Grug | barbarian | 18 17 16 8 8 16 | "
                        f"He carries a {weapon} | Orc | Former pit fighter"
            )
            await main.on_message(command)
        self.assertIn("Character created", command.reply.await_args.args[0])
        player = app.load_game_states()[123].players[1]
        self.assertIn("Greataxe", player.inventory)
        self.assertIn(weapon, player.inventory)
        self.assertEqual(request.await_count, 2)
        self.assertIn(
            "Equipment replacement was not explicitly stated",
            request.await_args_list[1].kwargs["messages"][-1]["content"],
        )

    async def test_creation_ignores_unmentioned_equipment_after_retry(self):
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({
                "additions": ["spellbook", "arcane focus"], "replacements": [],
            })), finish_reason="stop",
        )])
        request = AsyncMock(return_value=response)
        with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
             patch.object(app.llm.chat.completions, "create", request):
            command = make_message(
                content="!character create Richtofen | warlock | 14 16 14 15 18 14 | "
                        "Richtofen is a researcher, philosopher, and master of the arcane who is set "
                        "out to understand the causes of the blights on the lands. | Corvum | "
                        "Richtofen spent his childhood and adolescence tutoring and learning from "
                        "various colleges, institutions, and research parties of the human lands. | "
                        "Neurotic, investigative, and prone to study others."
            )
            await main.on_message(command)
        self.assertEqual(request.await_count, 2)
        self.assertIn("Character created", command.reply.await_args.args[0])
        self.assertIn("ignored", command.reply.await_args.args[0].lower())
        self.assertIn("!character inventory", command.reply.await_args.args[0])
        player = app.load_game_states()[123].players[1]
        self.assertEqual(player.inventory, list(starter_kits.STARTER_KITS["warlock"]))

    async def test_creation_keeps_mentioned_equipment_when_ignoring_unmentioned(self):
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps({
                "additions": ["silver key", "unmentioned sword"], "replacements": [],
            })), finish_reason="stop",
        )])
        with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
             patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=response)):
            command = make_message(
                content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                        "Carries a silver key | Elf | Sage"
            )
            await main.on_message(command)
        player = app.load_game_states()[123].players[1]
        self.assertIn("silver key", player.inventory)
        self.assertNotIn("unmentioned sword", player.inventory)
        self.assertIn("ignored", command.reply.await_args.args[0].lower())

    async def test_creation_accepts_corrected_equipment_without_warning(self):
        responses = [
            SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps({
                    "additions": additions, "replacements": [],
                })), finish_reason="stop",
            )])
            for additions in (["unmentioned sword"], ["silver key"])
        ]
        request = AsyncMock(side_effect=responses)
        with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
             patch.object(app.llm.chat.completions, "create", request):
            command = make_message(
                content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                        "Carries a silver key | Elf | Sage"
            )
            await main.on_message(command)
        self.assertEqual(request.await_count, 2)
        self.assertIn("silver key", app.load_game_states()[123].players[1].inventory)
        self.assertNotIn("ignored", command.reply.await_args.args[0].lower())

    async def test_equipment_extraction_failure_does_not_create_character(self):
        for content in (
            "not JSON",
            json.dumps({"additions": [42], "replacements": []}),
            json.dumps({"additions": [], "replacements": [{
                "old": "Greataxe", "new": "special maul", "evidence": "I carry a special maul"
            }]}),
            json.dumps({"additions": [], "replacements": [] , "unexpected": True}),
        ):
            with self.subTest(content=content):
                response = SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=content), finish_reason="stop"
                )])
                with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
                     patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=response)):
                    command = make_message(
                        content="!character create Aria | barbarian | 10 10 10 10 10 10 | Tall | Human | "
                                "I carry a special maul and a Greataxe"
                    )
                    await main.on_message(command)
                self.assertIn("no character was saved", command.reply.await_args.args[0])
                self.assertNotIn(123, app.game_states)
                self.assertFalse(app.GAME_STATE_PATH.exists())

    async def test_equipment_provider_errors_and_truncation_block_creation(self):
        responses = (
            story.OpenAIError("provider unavailable"),
            SimpleNamespace(choices=[]),
            SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content='{"additions":[],"replacements":[]}'),
                finish_reason="length",
            )]),
        )
        for response in responses:
            with self.subTest(response=response):
                request = AsyncMock(side_effect=response) if isinstance(response, Exception) else AsyncMock(return_value=response)
                with patch.object(characters, "extract_starting_equipment", wraps=real_extract_starting_equipment), \
                     patch.object(app.llm.chat.completions, "create", request):
                    command = make_message(
                        content="!character create Aria | wizard | 10 10 10 10 10 10 | Tall | Human | Sage"
                    )
                    await main.on_message(command)
                self.assertIn("no character was saved", command.reply.await_args.args[0])
                self.assertNotIn(123, app.game_states)
                self.assertFalse(app.GAME_STATE_PATH.exists())

    async def test_existing_character_details_can_be_updated_and_saved(self):
        self.authorize_player()
        await main.on_message(make_message(content="!character description A weathered cloak"))
        await main.on_message(make_message(content="!character personality Kind | and curious"))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        player = app.game_states[123].get_player(1)
        self.assertIsNotNone(player)
        assert player is not None
        self.assertEqual(player.description, "A weathered cloak")
        self.assertEqual(player.personality, "Kind | and curious")
        missing = make_message(content="!character description Another description", user_id=2)
        await main.on_message(missing)
        self.assertIn("don't have a character", missing.reply.await_args.args[0])
        restored = app.load_game_states()[123].get_player(1)
        assert restored is not None
        self.assertEqual(restored.description, "A weathered cloak")

    async def test_character_details_validate_and_save_atomically(self):
        too_long = make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                    + "x" * 5001 + " | Elf | Sage"
        )
        await main.on_message(too_long)
        self.assertIn("at most 5000 characters", too_long.reply.await_args.args[0])
        self.assertNotIn(123, app.game_states)
        self.authorize_player()
        await main.on_message(make_message(content="!character description " + "x" * 5000))
        invalid = make_message(content="!character personality Kind\nCurious")
        await main.on_message(invalid)
        self.assertIn("no line breaks", invalid.reply.await_args.args[0])
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            failed = make_message(content="!character description New description")
            await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        player = app.game_states[123].get_player(1)
        restored = app.load_game_states()[123].get_player(1)
        assert player is not None and restored is not None
        self.assertEqual(player.description, "x" * 5000)
        self.assertEqual(restored.description, "x" * 5000)
        self.assertEqual(player.personality, "")

    async def test_character_image_is_saved_shown_and_dm_gated(self):
        self.authorize_player()
        png = b"\x89PNG\r\n\x1a\nx"
        attachment = SimpleNamespace(content_type="image/png", size=len(png), read=AsyncMock(return_value=png))
        command = make_message(content="!character image")
        command.attachments = [attachment]
        await main.on_message(command)
        self.assertIn("saved", command.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].image, base64.b64encode(png).decode())

        stats = make_message(content="!character stats")
        await main.on_message(stats)
        self.assertIn("Image: Set", stats.reply.await_args.args[0])
        self.assertIn("file", stats.reply.await_args.kwargs)

        other = make_message(content="!character image <@1>", user_id=2)
        other.attachments = [attachment]
        await main.on_message(other)
        self.assertNotIn("saved", other.reply.await_args.args[0])

        bad = make_message(content="!character image")
        bad.attachments = [SimpleNamespace(content_type="image/png", size=3, read=AsyncMock(return_value=b"abc"))]
        await main.on_message(bad)
        self.assertIn("PNG, JPEG, or WebP", bad.reply.await_args.args[0])

        clear = make_message(content="!character image clear")
        clear.attachments = []
        await main.on_message(clear)
        self.assertEqual(app.load_game_states()[123].players[1].image, "")

    async def test_description_limit_applies_to_creation_and_updates(self):
        description = "d" * 5000
        create = make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | "
                    + description + " | Elf | Sage"
        )
        await main.on_message(create)
        self.assertIn("Character created", create.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].description, description)
        self.assertEqual(characters.extract_starting_equipment.await_args.args[0].description, description)

        rejected = make_message(content="!character description " + "x" * 5001)
        await main.on_message(rejected)
        self.assertIn("at most 5000 characters", rejected.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].players[1].description, description)
        self.assertEqual(app.load_game_states()[123].players[1].description, description)
        invalid = make_message(content="!character description First line\nSecond line")
        await main.on_message(invalid)
        self.assertIn("no line breaks", invalid.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].description, description)

    async def test_creation_details_respect_field_limits(self):
        limits = {"race": 1000, "background": 5000, "personality": 1000}
        for user_id, (field, limit) in enumerate(limits.items(), start=1):
            with self.subTest(field=field):
                details = {"race": "Elf", "background": "Sage", "personality": "Curious"}
                details[field] = "x" * limit
                command = make_message(
                    user_id=user_id,
                    content="!character create Aria | wizard | 10 10 10 10 10 10 | Tall | "
                            f"{details['race']} | {details['background']} | {details['personality']}",
                )
                await main.on_message(command)
                self.assertIn("Character created", command.reply.await_args.args[0])
                self.assertEqual(getattr(app.load_game_states()[123].players[user_id], field), "x" * limit)
                details[field] += "x"
                rejected = make_message(
                    user_id=user_id + 10,
                    content="!character create Aria | wizard | 10 10 10 10 10 10 | Tall | "
                            f"{details['race']} | {details['background']} | {details['personality']}",
                )
                await main.on_message(rejected)
                self.assertIn(f"{field.title()} must be at most {limit} characters", rejected.reply.await_args.args[0])
                self.assertNotIn(user_id + 10, app.game_states[123].players)

        updated = make_message(content="!character personality " + "y" * 1000)
        await main.on_message(updated)
        self.assertEqual(app.load_game_states()[123].players[1].personality, "y" * 1000)
        rejected = make_message(content="!character personality " + "z" * 1001)
        await main.on_message(rejected)
        self.assertIn("Personality must be at most 1000 characters", rejected.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].personality, "y" * 1000)

    async def test_dm_background_edit_accepts_5000_and_rejects_5001(self):
        self.authorize_player()
        command = make_message(gm=True, content="!dm character set <@1> | background | " + "b" * 5000)
        await main.on_message(command)
        self.assertIn("Updated", command.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].background, "b" * 5000)
        rejected = make_message(gm=True, content="!dm character set <@1> | background | " + "c" * 5001)
        await main.on_message(rejected)
        self.assertIn("5000", rejected.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].players[1].background, "b" * 5000)

    async def test_character_import_background_limit(self):
        data = character_sheet()
        data["background"] = "b" * 5000
        state = gamestate.GameStateManager()
        player, _ = await characters.create_character(state, 1, data, 123, 1, freeform_import=True)
        self.assertEqual(len(player.background), 5000)
        data["background"] += "b"
        with self.assertRaisesRegex(ValueError, "5000"):
            await characters.create_character(state, 2, data, 123, 1, freeform_import=True)
        self.assertNotIn(2, state.players)

    def test_old_characters_load_without_description_or_personality(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        saved = state.to_dict()
        players = saved["players"]
        assert isinstance(players, list)
        player_data = players[0]
        del player_data["description"]
        del player_data["personality"]
        del player_data["learned_abilities"]
        loaded = gamestate.GameStateManager.from_dict(saved)
        player = loaded.get_player(1)
        assert player is not None
        self.assertEqual(player.description, "")
        self.assertEqual(player.personality, "")
        player_data["description"] = 123
        with self.assertRaisesRegex(ValueError, "Description"):
            gamestate.GameStateManager.from_dict(saved)

    async def test_dm_can_return_to_creation_without_resetting_campaign(self):
        self.authorize_player()
        state = app.game_states[123]
        state.current_state = gamestate.GameState.EPILOGUE
        state.instructions.append("Remember the tower.")
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open the gate")
        app.save_game_state(123, state)
        app.campaign_transcripts["123"] = [{"role": "assistant", "content": "The tower stands."}]

        denied = make_message(content="!dm state creation")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].current_state, gamestate.GameState.EPILOGUE)

        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            failed = make_message(content="!dm state creation", gm=True)
            await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].current_state, gamestate.GameState.EPILOGUE)
        self.assertEqual(app.load_game_states()[123].current_state, gamestate.GameState.EPILOGUE)

        command = make_message(content="!dm state creation", gm=True)
        await main.on_message(command)
        self.assertIn("character creation", command.reply.await_args.args[0])
        loaded = app.load_game_states()[123]
        self.assertEqual(loaded.current_state, gamestate.GameState.CHARACTER_CREATION)
        self.assertIsNotNone(loaded.get_player(1))
        self.assertIn(1, loaded.pending_checks)
        self.assertEqual(loaded.instructions, ["Remember the tower."])
        self.assertEqual(app.campaign_transcripts["123"][0]["content"], "The tower stands.")
        await main.on_message(make_message(
            content="!character create Borin | fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler", user_id=2
        ))
        self.assertIsNotNone(app.load_game_states()[123].get_player(2))
        await main.on_message(make_message(content="!dm creation end", gm=True))
        self.assertEqual(app.load_game_states()[123].current_state, gamestate.GameState.PROLOGUE)

    async def test_dm_creation_character_management_and_persistence(self):
        create = make_message(
            content="!dm character create <@2> | Borin | fighter | 14 12 14 10 10 10 | "
                    "A traveler | Dwarf | Soldier | Kind", gm=True,
        )
        await main.on_message(create)
        self.assertIn("Character created", create.reply.await_args.args[0])
        duplicate = make_message(
            content="!dm character create <@2> | Other | wizard | 10 10 10 10 10 10 | "
                    "Traveler | Elf | Sage", gm=True,
        )
        await main.on_message(duplicate)
        self.assertIn("already have a character", duplicate.reply.await_args.args[0])
        listing = make_message(content="!dm character list", gm=True)
        await main.on_message(listing)
        self.assertIn("<@2>: Borin", listing.reply.await_args.args[0])
        edits = (
            ("name", "Borin II"), ("class", "wizard"), ("race", "Elf"),
            ("background", "Scholar"), ("description", "A mage"), ("personality", "Curious"),
            ("alignment", "Good"), ("strength", "16"), ("dexterity", "15"),
            ("constitution", "16"), ("intelligence", "16"), ("wisdom", "14"),
            ("charisma", "13"), ("max_health", "200"), ("health", "150"),
            ("max_mana", "120"), ("mana", "100"), ("gold", "42"),
            ("xp", "300"), ("level", "2"), ("inventory", '["Staff", "Staff"]'),
            ("learned_abilities", '["Arcane Bolt"]'),
        )
        for field, value in edits:
            message = make_message(content=f"!dm character set <@2> | {field} | {value}", gm=True)
            await main.on_message(message)
            self.assertIn("Updated", message.reply.await_args.args[0], field)
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        player = app.game_states[123].players[2]
        self.assertEqual((player.name, player.character_class, player.race, player.alignment),
                         ("Borin II", "wizard", "Elf", "Good"))
        self.assertEqual((player.health, player.max_health, player.mana, player.max_mana), (150, 200, 100, 120))
        self.assertEqual((player.experience, player.level, player.gold), (300, 2, 42))
        self.assertEqual(player.inventory, ["Staff", "Staff"])
        self.assertEqual(player.learned_abilities, ["Arcane Bolt"])
        await main.on_message(make_message(
            content="!dm character set <@2> | inventory_add | Silver | Key", gm=True,
        ))
        await main.on_message(make_message(
            content="!dm character set <@2> | inventory_drop | staff", gm=True,
        ))
        self.assertEqual(app.load_game_states()[123].players[2].inventory, ["Staff", "Silver | Key"])
        shown = make_message(content="!dm character show <@2>", gm=True)
        await main.on_message(shown)
        self.assertIn("Alignment: Good", shown.reply.await_args.args[0])
        self.assertIn("Silver | Key", shown.reply.await_args.args[0])

    async def test_dm_character_controls_validation_phase_and_delete(self):
        self.authorize_player()
        before = app.game_states[123].to_dict()
        for content in (
            '!dm character set <@1> | strength | 31',
            '!dm character set <@1> | inventory | ["", "Rope"]',
            '!dm character set <@1> | learned_abilities | ["Invalid"]',
            '!dm character set <@1> | max_health | 10',
        ):
            message = make_message(content=content, gm=True)
            await main.on_message(message)
            self.assertNotIn("Updated", message.reply.await_args.args[0])
            self.assertEqual(app.load_game_states()[123].to_dict(), before)
        denied = make_message(content="!dm character set <@1> | gold | 999")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            failed = make_message(content="!dm character set <@1> | gold | 42", gm=True)
            await main.on_message(failed)
        self.assertIn("Could not save", failed.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].to_dict(), before)
        await main.on_message(make_message(content="!dm creation end", gm=True))
        for content in ("!dm character delete <@1> confirm",):
            blocked = make_message(content=content, gm=True)
            await main.on_message(blocked)
            self.assertIn("only available during character creation", blocked.reply.await_args.args[0])
        listed = make_message(content="!dm character list", gm=True)
        await main.on_message(listed)
        self.assertIn("Characters", listed.reply.await_args.args[0])
        await main.on_message(make_message(content="!dm character set <@1> | gold | 42", gm=True))
        self.assertEqual(app.load_game_states()[123].get_player(1).gold, 42)
        await main.on_message(make_message(content="!dm state creation", gm=True))
        await main.on_message(make_message(content="!dm party add <@1>", gm=True))
        preview = make_message(content="!dm character delete <@1>", gm=True)
        await main.on_message(preview)
        self.assertIn("permanent", preview.reply.await_args.args[0])
        self.assertIsNotNone(app.load_game_states()[123].get_player(1))
        await main.on_message(make_message(content="!dm character delete <@1> confirm", gm=True))
        loaded = app.load_game_states()[123]
        self.assertIsNone(loaded.get_player(1))
        self.assertFalse(loaded.party)

    async def test_dm_character_edit_blocks_pending_check_and_can_reset_maxima(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "open door")
        app.save_game_state(123, state)
        blocked = make_message(content="!dm character set <@1> | gold | 42", gm=True)
        await main.on_message(blocked)
        self.assertIn("pending check", blocked.reply.await_args.args[0])
        del state.pending_checks[1]
        app.save_game_state(123, state)
        for field, value in (("max_health", "200"), ("max_mana", "200"),
                             ("max_health", "default"), ("max_mana", "default")):
            command = make_message(content=f"!dm character set <@1> | {field} | {value}", gm=True)
            await main.on_message(command)
            self.assertIn("Updated", command.reply.await_args.args[0])
        player = app.load_game_states()[123].players[1]
        self.assertIsNone(player.max_health_override)
        self.assertIsNone(player.max_mana_override)

    async def test_dm_character_creation_equipment_failure_preserves_state(self):
        create = make_message(
            content="!dm character create <@2> | Borin | fighter | 14 12 14 10 10 10 | "
                    "A traveler | Dwarf | Soldier", gm=True,
        )
        with patch.object(characters, "extract_starting_equipment", side_effect=story.OpenAIError("unavailable")):
            await main.on_message(create)
        self.assertIn("no character was saved", create.reply.await_args.args[0])
        self.assertNotIn(123, app.game_states)
        self.assertFalse(app.GAME_STATE_PATH.exists())

    def test_old_characters_without_maximum_overrides_still_load(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6,
                            description="Adventurer", race="Human", background="Traveler")
        saved = state.to_dict()
        del saved["players"][0]["max_health_override"]
        del saved["players"][0]["max_mana_override"]
        player = gamestate.GameStateManager.from_dict(saved).players[1]
        self.assertEqual((player.max_health, player.max_mana), (100, 50))

    async def test_dm_health_maximum_is_used_by_scene_health_updates(self):
        self.authorize_player()
        await main.on_message(make_message(content="!dm character set <@1> | max_health | 200", gm=True))
        await main.on_message(make_message(content="!dm character set <@1> | health | 190", gm=True))
        await main.on_message(make_message(content="!dm scene create Road | A road", gm=True))
        await main.on_message(make_message(content="!dm scene enter Road | <@1>", gm=True))
        state = app.load_game_states()[123]
        campaign_tracking.apply_model_tool(
            state, "update_entity_health", json.dumps({"entity_name": "Aria", "hp_change": 30}),
        )
        self.assertEqual(state.players[1].health, 200)

    async def test_only_gm_can_end_creation_and_phase_survives_restart(self):
        early = make_message(content="!dm state advance", gm=True)
        await main.on_message(early)
        early.reply.assert_awaited_once_with("Use !dm creation end to end character creation.")
        rejected = make_message(content="!dm creation end")
        await main.on_message(rejected)
        self.assertFalse(app.GAME_STATE_PATH.exists())
        rejected.reply.assert_awaited_once_with("Only members with DM privileges or Manage Server can use DM commands.")

        await main.on_message(make_message(content="!dm creation end", gm=True))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        self.assertEqual(app.game_states[123].current_state.name, "PROLOGUE")
        creation = make_message(content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
        await main.on_message(creation)
        self.assertIn("Character created:", creation.reply.await_args.args[0])
        self.assertIsNotNone(app.load_game_states()[123].get_player(1))
        await main.on_message(make_message(content="!dm state advance", gm=True))
        self.assertEqual(app.load_game_states()[123].current_state.name, "CHAPTER_ONE")
        for _ in range(3):
            await main.on_message(make_message(content="!dm state advance", gm=True))
        self.assertEqual(app.load_game_states()[123].current_state.name, "EPILOGUE")
        final = make_message(content="!dm state advance", gm=True)
        await main.on_message(final)
        final.reply.assert_awaited_once_with("The campaign is already in the epilogue.")

    async def test_late_joiner_must_create_a_character_before_playing(self):
        await main.on_message(make_message(content="!dm creation end", gm=True))
        request = AsyncMock(return_value=model_response("The newcomer arrives."))
        with patch.object(app.llm.chat.completions, "create", request):
            blocked = make_message(content="I enter the tavern.", user_id=2)
            await main.on_message(blocked)
            request.assert_not_awaited()
            self.assertIn("Create a character first", blocked.reply.await_args.args[0])
            self.assertNotIn(123, app.campaign_sessions)
            await main.on_message(make_message(
                content="!character create Borin | fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler", user_id=2
            ))
            action = make_message(content="I enter the tavern.", user_id=2)
            await main.on_message(action)
        request.assert_awaited_once()
        self.assertIn("The newcomer arrives.", action.reply.await_args.args[0])
        self.assertIsNotNone(app.load_game_states()[123].get_player(2))

    async def test_gm_can_grant_and_revoke_character_exemptions(self):
        denied = make_message(content="!dm character skip <@2>")
        await main.on_message(denied)
        self.assertIn("Only members", denied.reply.await_args.args[0])
        invalid = make_message(content="!dm character skip everyone", gm=True)
        await main.on_message(invalid)
        self.assertIn("Mention one user", invalid.reply.await_args.args[0])
        self.assertFalse(app.GAME_STATE_PATH.exists())

        self_skip = make_message(content="!dm character skip", gm=True)
        await main.on_message(self_skip)
        self.assertIn("<@1>", self_skip.reply.await_args.args[0])
        self.assertIsNotNone(self_skip.reply.await_args.kwargs["allowed_mentions"])
        await main.on_message(make_message(content="!dm character skip <@!2>", gm=True))
        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        self.assertEqual(app.game_states[123].character_exemptions, {1, 2})

        await main.on_message(make_message(content="!dm character require <@2>", gm=True))
        self.assertEqual(app.load_game_states()[123].character_exemptions, {1})
        blocked = make_message(user_id=2)
        request = AsyncMock()
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(blocked)
        request.assert_not_awaited()
        self.assertIn("Create a character first", blocked.reply.await_args.args[0])
        await main.on_message(make_message(
            content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler", user_id=1
        ))
        self.assertEqual(app.load_game_states()[123].character_exemptions, set())
        self.assertIsNotNone(app.load_game_states()[123].get_player(1))
        existing = make_message(content="!dm character skip", gm=True)
        await main.on_message(existing)
        self.assertIn("already has a character", existing.reply.await_args.args[0])
        request = AsyncMock(return_value=model_response("", "strength"))
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I force the door.")
            await main.on_message(action)
        self.assertIn("!character roll strength", action.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].pending_checks[1].ability, "strength")
        self.assertNotIn("current player is exempt", request.await_args.kwargs["messages"][1]["content"])

    async def test_exemption_write_failure_preserves_existing_state(self):
        await main.on_message(make_message(content="!dm character skip", gm=True))
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            grant = make_message(content="!dm character skip <@2>", gm=True)
            await main.on_message(grant)
            revoke = make_message(content="!dm character require", gm=True)
            await main.on_message(revoke)
            create = make_message(content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
            await main.on_message(create)
        self.assertIn("Could not save", grant.reply.await_args.args[0])
        self.assertIn("Could not save", revoke.reply.await_args.args[0])
        self.assertIn("Could not save", create.reply.await_args.args[0])
        self.assertEqual(app.game_states[123].character_exemptions, {1})
        self.assertEqual(app.load_game_states()[123].character_exemptions, {1})
        self.assertIsNone(app.game_states[123].get_player(1))

    async def test_exempt_player_never_gets_a_pending_check(self):
        await main.on_message(make_message(content="!dm character skip <@2>", gm=True))
        await main.on_message(make_message(content="!dm rolls all", gm=True))
        request = AsyncMock(side_effect=[
            model_response("Roll first.", "strength"),
            model_response("The door opens."),
        ])
        action = make_message(content="I open the door.", user_id=2)
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(action)
        self.assertEqual(request.await_count, 2)
        self.assertIn("takes precedence over the roll-frequency policy",
                      request.await_args_list[0].kwargs["messages"][1]["content"])
        self.assertIn("The door opens.", action.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].pending_checks, {})
        self.assertNotIn("Roll first.", str(app.campaign_transcripts))

        request = AsyncMock(return_value=model_response("Roll first.", "strength"))
        action = make_message(content="I try again.", user_id=2)
        with patch.object(app.llm.chat.completions, "create", request):
            await main.on_message(action)
        self.assertEqual(request.await_count, 2)
        self.assertIn("Roll first.", action.reply.await_args.args[0])
        self.assertEqual(app.load_game_states()[123].pending_checks, {})

    def test_invalid_saved_exemptions_are_rejected(self):
        state = gamestate.GameStateManager()
        state.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        for invalid in ([0], [True], ["2"], [2, 2], [1], {"2": True}):
            with self.subTest(invalid=invalid):
                saved = state.to_dict()
                saved["character_exemptions"] = invalid
                with self.assertRaisesRegex(ValueError, "Invalid character exemptions"):
                    gamestate.GameStateManager.from_dict(saved)

    async def test_game_state_write_failure_does_not_change_live_state(self):
        command = make_message(content="!character create Aria | wizard | 10 10 10 10 10 10 | Adventurer | Human | Traveler")
        with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            await main.on_message(command)
        self.assertNotIn(123, app.game_states)
        command.reply.assert_awaited_once_with(
            "Could not save your character; check the bot logs."
        )

    async def test_pending_check_blocks_actor_and_survives_restart_until_resolved(self):
        await main.on_message(make_message(
            content="!character create Aria | wizard | 16 10 10 10 10 10 | Adventurer | Human | Traveler"
        ))
        await main.on_message(make_message(
            content="!character create Borin | fighter | 10 10 10 10 10 10 | Adventurer | Human | Traveler", user_id=2
        ))
        request = AsyncMock(side_effect=[
            model_response("The door opens.", "strength"),
            model_response("The torch flickers."),
            model_response("The door bursts open."),
        ])
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="I force open the locked door.")
            await main.on_message(action)
            self.assertEqual(app.game_states[123].pending_checks[1].ability, "strength")
            self.assertNotIn("door opens", action.reply.await_args.args[0])

            blocked = make_message(content="I go inside.")
            await main.on_message(blocked)
            blocked.reply.assert_awaited_once_with("Roll first with `!character roll strength`.")
            wrong_roll = make_message(content="!character roll dexterity")
            await main.on_message(wrong_roll)
            wrong_roll.reply.assert_awaited_once_with(
                "Your pending action requires `!character roll strength`."
            )
            other = make_message(content="I examine the torch.", user_id=2)
            await main.on_message(other)
            other.reply.assert_awaited_once()
            self.assertEqual(request.await_count, 2)
            self.assertIn("Do not resolve this other player's pending action",
                          request.await_args.kwargs["messages"][3]["content"])

            app.game_states.clear()
            app.game_states.update(app.load_game_states())
            state = app.game_states[123]
            state.pending_checks[2] = gamestate.PendingCheck("dexterity", "Dodge the torch")
            app.save_game_state(123, state)
            app.player_api_keys[1] = "player-test-key"
            app.campaign_sessions.clear()
            app.campaign_transcripts.clear()
            with patch.object(characters.random, "randint", return_value=12):
                roll = make_message(content="!character roll strength")
                await main.on_message(roll)
            self.assertEqual(roll.reply.await_args_list[0].args[0], "Strength check: 12 +3 = 15.")
            self.assertIn("The door bursts open.", roll.reply.await_args_list[1].args[0])
            self.assertEqual(request.await_count, 3)

        self.assertNotIn(1, app.load_game_states()[123].pending_checks)
        self.assertIn(2, app.load_game_states()[123].pending_checks)
        self.assertEqual(request.await_args.kwargs["extra_headers"], {"Authorization": "Bearer player-test-key"})
        context = request.await_args.kwargs["messages"]
        self.assertTrue(any("I force open the locked door." in item["content"] and
                            "12 +3 = 15" in item["content"] for item in context))
        self.assertTrue(any("Do not resolve this other player's pending action" in item["content"]
                            for item in context))
        self.assertNotIn("!character roll", str(app.campaign_transcripts["123"]))
        self.assertEqual(app.campaign_transcripts["123"][-1]["content"], "The door bursts open.")

    async def test_invalid_structured_response_and_missing_character_fail_closed(self):
        self.authorize_player()
        malformed = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content='{"narrative":"Oops","check_ability":"luck"}'))
        ])
        with patch.object(app.llm.chat.completions, "create", AsyncMock(return_value=malformed)):
            message = make_message(content="I try something.")
            await main.on_message(message)
        self.assertEqual(app.campaign_sessions[123], [app.DM_PERSONA])
        message.reply.assert_awaited_once_with(
            "*(The DM is checking their notes. Please try again in a moment.)*"
        )
        request = AsyncMock(return_value=model_response("", "strength"))
        with patch.object(app.llm.chat.completions, "create", request):
            no_character = make_message(content="I force the door.", user_id=2)
            await main.on_message(no_character)
        request.assert_not_awaited()
        self.assertIsNone(app.game_states[123].get_player(2))
        self.assertIn("Create a character first", no_character.reply.await_args.args[0])

    async def test_invalid_story_json_is_retried_with_current_model(self):
        self.authorize_player()
        invalid = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content="{\"story\": 1}"), finish_reason="stop")
        ])
        request = AsyncMock(side_effect=[invalid, model_response("The party reaches town.")])
        with patch.object(app, "PLANNING_MODEL", "test/planner"), patch.object(
            app.llm.chat.completions, "create", request
        ):
            await main.on_message(make_message(content="!dm model planning", gm=True))
            action = make_message(content="We travel to town.")
            await main.on_message(action)
        self.assertEqual(request.await_count, 2)
        self.assertTrue(all(call.kwargs["model"] == "test/planner" for call in request.await_args_list))
        self.assertIn("The party reaches town.", action.reply.await_args.args[0])
        self.assertEqual(len(app.campaign_transcripts["123"]), 2)
        self.assertNotIn("Not JSON", str(app.campaign_transcripts))

    async def test_truncated_story_response_retries_and_failure_leaves_no_turn(self):
        self.authorize_player()
        truncated = model_response("This looks complete.")
        truncated.choices[0].finish_reason = "length"
        request = AsyncMock(return_value=truncated)
        with patch.object(app.llm.chat.completions, "create", request):
            action = make_message(content="We travel to town.")
            await main.on_message(action)
        self.assertEqual(request.await_count, 2)
        self.assertIn("Please try again", action.reply.await_args.args[0])
        self.assertEqual(app.campaign_sessions[123], [app.DM_PERSONA])
        self.assertNotIn("123", app.campaign_transcripts)
        self.assertEqual(app.load_game_states()[123].pending_checks, {})

    async def test_failed_pending_save_and_resolution_do_not_lose_or_reroll_check(self):
        await main.on_message(make_message(
            content="!character create Aria | wizard | 16 10 10 10 10 10 | Adventurer | Human | Traveler"
        ))
        with patch.object(
            app.llm.chat.completions, "create",
            AsyncMock(return_value=model_response("", "strength"))
        ):
            with patch.object(app, "save_json_file", side_effect=OSError("disk full")):
                await main.on_message(make_message(content="I force the door."))
            self.assertEqual(app.game_states[123].pending_checks, {})
            await main.on_message(make_message(content="I force the door."))

        with patch.object(characters.random, "randint", return_value=12) as dice, patch.object(
            app.llm.chat.completions, "create", AsyncMock(side_effect=story.OpenAIError("failed"))
        ):
            failed = make_message(content="!character roll strength")
            await main.on_message(failed)
        dice.assert_called_once()
        self.assertIn("Your roll is saved", failed.reply.await_args_list[-1].args[0])
        self.assertIn("12 +3 = 15", app.load_game_states()[123].pending_checks[1].result)
        self.assertEqual(sum("Bot-rolled check" in turn["content"]
                             for turn in app.campaign_transcripts["123"]), 1)

        app.game_states.clear()
        app.game_states.update(app.load_game_states())
        app.campaign_sessions.clear()
        with patch.object(app.llm.chat.completions, "create", AsyncMock()) as request:
            wrong_roll = make_message(content="!character roll dexterity")
            await main.on_message(wrong_roll)
        request.assert_not_awaited()
        self.assertIn("requires `!character roll strength`", wrong_roll.reply.await_args.args[0])
        with patch.object(
            app.llm.chat.completions, "create",
            AsyncMock(return_value=model_response("The door opens."))
        ), patch.object(app, "save_json_file", side_effect=OSError("disk full")):
            failed = make_message(content="!character roll strength")
            await main.on_message(failed)
            self.assertIn("Could not save your resolved check", failed.reply.await_args_list[-1].args[0])
            self.assertIn("!character roll strength", failed.reply.await_args_list[-1].args[0])
        self.assertIn("12 +3 = 15", app.load_game_states()[123].pending_checks[1].result)
        with patch.object(characters.random, "randint") as dice, patch.object(
            app.llm.chat.completions, "create", AsyncMock(return_value=model_response("The door opens."))
        ):
            retry = make_message(content="!character roll strength")
            await main.on_message(retry)
        dice.assert_not_called()
        self.assertIn("Using your saved roll", retry.reply.await_args_list[0].args[0])
        self.assertIn("The door opens.", retry.reply.await_args_list[1].args[0])
        self.assertNotIn(1, app.load_game_states()[123].pending_checks)
        self.assertEqual(sum("Bot-rolled check" in turn["content"]
                             for turn in app.campaign_transcripts["123"]), 1)

    async def test_failed_roll_save_does_not_attempt_resolution(self):
        self.authorize_player()
        state = app.game_states[123]
        state.pending_checks[1] = gamestate.PendingCheck("strength", "Open the door")
        app.save_game_state(123, state)
        request = AsyncMock()
        with patch.object(characters.random, "randint", return_value=12), patch.object(
            app, "save_game_state", side_effect=OSError("disk full")
        ), patch.object(app.llm.chat.completions, "create", request):
            roll = make_message(content="!character roll strength")
            await main.on_message(roll)
        request.assert_not_awaited()
        self.assertIn("Could not save your roll", roll.reply.await_args.args[0])
        self.assertIsNone(app.load_game_states()[123].pending_checks[1].result)
        self.assertNotIn("123", app.campaign_transcripts)

    def test_existing_game_states_without_pending_checks_still_load(self):
        manager = gamestate.GameStateManager()
        manager.create_player(1, "Aria", "wizard", [10] * 6, description="Adventurer", race="Human", background="Traveler")
        saved = manager.to_dict()
        del saved["pending_checks"]
        del saved["instructions"]
        del saved["roll_frequency"]
        del saved["character_exemptions"]
        del saved["dm_users"]
        loaded = gamestate.GameStateManager.from_dict(saved)
        self.assertEqual(loaded.player_count, 1)
        self.assertEqual(loaded.pending_checks, {})
        self.assertEqual(loaded.instructions, [])
        self.assertEqual(loaded.roll_frequency.value, "standard")
        self.assertEqual(loaded.character_exemptions, set())
        self.assertEqual(loaded.dm_users, set())
        saved["roll_frequency"] = "invalid"
        with self.assertRaisesRegex(ValueError, "Invalid campaign roll frequency"):
            gamestate.GameStateManager.from_dict(saved)

    def test_long_response_is_split_without_truncating_words(self):
        text = "word " * 1000
        chunks = message_utils.message_chunks(text)
        self.assertTrue(all(0 < len(chunk) <= 2000 for chunk in chunks))
        self.assertEqual(" ".join(chunks), text.strip())


if __name__ == "__main__":
    unittest.main()
