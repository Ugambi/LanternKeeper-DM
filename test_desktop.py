import base64
import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from openai import OpenAIError
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDockWidget, QMessageBox

from core.campaign_data import prepare_campaign
from core.gamestate import GameStateManager, PendingCheck
from core.review_content import add_entry, list_entries, review_entry
from dm_app.core.engine import DesktopEngine
from dm_app.core.storage import DesktopStorage
from dm_app.__main__ import choose_campaign, choose_session
from dm_app.ui.main_window import MainWindow


CREATE = "!character create Aria | fighter | 14 12 14 10 10 10 | A guard | Human | Soldier"


class FakeStream:
    def __init__(self, fail=False, failure="Connection lost"):
        self.fail = fail
        self.failure = failure
        self.closed = False

    def __iter__(self):
        yield SimpleNamespace(
            usage=None, choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content="The gate "))]
        )
        if self.fail:
            raise RuntimeError(self.failure)
        yield SimpleNamespace(
            usage=None, choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content="opens."))]
        )
        yield SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3, total_tokens=10), choices=[]
        )

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, stream):
        self.stream = stream
        self.messages = None
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        self.messages = kwargs["messages"]
        self.requested_model = kwargs["model"]
        return self.stream


class JsonStream(FakeStream):
    def __init__(self, chunks):
        super().__init__()
        self.chunks = chunks

    def __iter__(self):
        for content in self.chunks:
            yield SimpleNamespace(
                usage=None, choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content=content))]
            )
        yield SimpleNamespace(
            usage=None, choices=[SimpleNamespace(finish_reason="stop", delta=SimpleNamespace(content=None))]
        )


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.campaign = Path(self.temp.name) / "Campaign"
        self.paths = prepare_campaign(self.campaign)
        self.storage = DesktopStorage(self.campaign)

    def tearDown(self):
        self.temp.cleanup()

    def engine(self, is_dm=True):
        return DesktopEngine(self.storage, is_dm=is_dm, model="test/model")

    def test_isolated_round_trip_and_command_authorization(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm scene create Tavern | A busy room")
        engine.command("!dm entity create Guard | A guard")
        engine.command("!dm scene enter Tavern | Guard")
        engine.command("!dm scene enter Tavern | Aria")
        engine.save()
        self.assertTrue(self.storage.session.is_file())
        self.assertFalse(self.paths.game_state.exists())
        loaded = self.engine(is_dm=False)
        self.assertEqual(loaded.state.players[1].name, "Aria")
        self.assertEqual(loaded.state.scenes["tavern"].entities, ["entity:guard", "player:1"])
        with self.assertRaises(PermissionError):
            loaded.command("!dm entity set Guard | hp | 10")
        self.assertIsNone(loaded.state.entities["guard"].hp)

    def test_tracking_failure_does_not_leave_partial_changes(self):
        engine = self.engine()
        engine.command("!dm entity create Guard | A guard")
        engine.command("!dm entity set Guard | max_hp | 10")
        with self.assertRaises(ValueError):
            engine.command("!dm entity set Guard | hp | 20")
        self.assertIsNone(engine.state.entities["guard"].hp)

    def test_character_commands_update_selected_character_and_persist(self):
        engine = self.engine(is_dm=False)
        engine.command(CREATE + " | Curious")
        self.assertIn("Curious", engine.command("!character sheet"))
        engine.command("!character inventory add Rope")
        engine.command("!character inventory drop rope")
        engine.command("!character description A veteran")
        engine.command("!character learn Shield Wall")
        with self.assertRaises(ValueError):
            engine.command("!character learn Shield Wall")
        engine.save()
        player = self.engine(is_dm=False).state.players[1]
        self.assertEqual(player.description, "A veteran")
        self.assertEqual(player.learned_abilities, ["Shield Wall"])
        self.assertNotIn("Rope", player.inventory)

    def test_character_exemption_allows_story_without_a_sheet(self):
        engine = self.engine()
        engine.command("!dm character skip")
        with self.assertRaisesRegex(ValueError, "already exempt"):
            engine.command("!dm character skip")
        engine.save()
        player = self.engine(is_dm=False)
        client = FakeClient(JsonStream(['{"check_ability":"strength","narrative":"The gate opens."}']))
        chunks = []
        self.assertEqual(player.story("Open the gate", client, chunks.append), "The gate opens.")
        self.assertEqual("".join(chunks), "The gate opens.")
        self.assertEqual(player.state.pending_checks, {})
        self.assertIn("without requesting a check", str(client.messages))
        engine.command("!dm character require")
        with self.assertRaisesRegex(ValueError, "Select or create"):
            engine.story("Open the gate", client, lambda _: None)
        with self.assertRaises(PermissionError):
            player.command("!dm character skip 2")

    def test_character_creation_extracts_equipment_and_rolls_back_on_failure(self):
        engine = self.engine(is_dm=False)
        command = "!character create Aria | fighter | 14 12 14 10 10 10 | Carries a silver key | Human | Soldier"

        def response(data):
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content=json.dumps(data)),
            )])

        client = FakeClient(None)
        with patch.object(client, "create", side_effect=[
            response({"additions": ["invented crown"], "replacements": []}),
            response({"additions": ["silver key"], "replacements": []}),
        ]) as create:
            engine.model_command(command, client, lambda _: None)
        self.assertEqual(create.call_count, 2)
        self.assertIn("silver key", engine.state.players[1].inventory)
        self.assertNotIn("invented crown", engine.state.players[1].inventory)
        engine.save()
        self.assertIn("silver key", self.engine().state.players[1].inventory)

        other = self.engine(is_dm=False)
        with patch.object(client, "create", side_effect=[
            response({"bad": True}), response({"bad": True}),
        ]):
            with self.assertRaises(OpenAIError):
                other.model_command(command.replace("Aria", "Borin"), client, lambda _: None)
        self.assertEqual(list(other.state.players), [1])

    def test_dm_character_commands_are_private_and_atomic(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm character create 7 | Borin | fighter | 10 10 10 10 10 10 | A guard | Dwarf | Soldier")
        engine.command("!dm character set Borin | health | 50")
        with self.assertRaises(ValueError):
            engine.command("!dm character set Borin | health | 50000")
        self.assertEqual(engine.state.players[7].health, 50)
        engine.command("!dm xp Borin 300")
        self.assertEqual(engine.state.players[7].experience, 300)
        engine.command("!dm creation end")
        with self.assertRaises(ValueError):
            engine.command("!dm character delete Borin confirm")
        engine.is_dm = False
        with self.assertRaises(PermissionError):
            engine.command("!dm character show Borin")

    def test_dm_notes_instructions_and_history_saves_are_manual_and_persistent(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm notes set The northern gate is locked.")
        engine.command("!dm instructions add Use a hopeful tone.")
        engine.history.append({"role": "assistant", "content": "The gate is closed."})
        engine.command("!dm history save")
        self.assertFalse(self.storage.session.exists())
        engine.history.clear()
        engine.command("!dm history load 1")
        client = FakeClient(FakeStream())
        engine.story("Look around", client, lambda _: None)
        self.assertIn("northern gate", str(client.messages))
        self.assertIn("hopeful tone", str(client.messages))
        engine.save()
        loaded = self.engine()
        self.assertEqual(loaded.notes, "The northern gate is locked.")
        self.assertEqual(loaded.state.instructions, ["Use a hopeful tone."])
        self.assertEqual(loaded.history_saves[0][0]["content"], "The gate is closed.")

    def test_imported_pending_roll_is_reused_and_only_resolved_after_success(self):
        engine = self.engine(is_dm=False)
        engine.command(CREATE)
        engine.state.pending_checks[1] = PendingCheck("strength", "Open the gate")
        with self.assertRaisesRegex(ValueError, "Roll first"):
            engine.story("Open it", FakeClient(FakeStream()), lambda _: None)
        engine.command("!character roll strength")
        result = engine.state.pending_checks[1].result
        self.assertIn(result, engine.command("!character roll strength"))
        engine.save()
        engine = self.engine(is_dm=False)
        self.assertEqual(engine.state.pending_checks[1].result, result)
        with self.assertRaisesRegex(ValueError, "Enter continue"):
            engine.story("New action", FakeClient(FakeStream()), lambda _: None)
        with self.assertRaises(RuntimeError):
            engine.story("continue", FakeClient(FakeStream(fail=True)), lambda _: None)
        self.assertEqual(engine.state.pending_checks[1].result, result)
        client = FakeClient(FakeStream())
        engine.story("continue", client, lambda _: None)
        self.assertIn("Open the gate", str(client.messages))
        self.assertNotIn(1, engine.state.pending_checks)

    def test_roll_policy_requests_check_and_streams_only_safe_narration(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm rolls all")
        chunks = []
        client = FakeClient(JsonStream([
            '{"check_ability":"strength","narrative":"The door opens."}'
        ]))
        result = engine.story("Force the door", client, chunks.append)
        self.assertIn("!character roll strength", result)
        self.assertNotIn("door opens", "".join(chunks))
        self.assertIn("Roll-frequency policy (all)", str(client.messages))
        self.assertEqual(engine.state.pending_checks[1].action, "Force the door")
        engine.command("!character roll strength")
        chunks.clear()
        client = FakeClient(JsonStream(['{"check_ability":null,"narrative":"The ', 'door opens."}']))
        self.assertEqual(engine.story("continue", client, chunks.append), "The door opens.")
        self.assertEqual(chunks, ["The ", "door opens."])
        self.assertNotIn(1, engine.state.pending_checks)

    def test_tracking_applies_shared_tools_and_hides_dm_updates(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm tracking on")
        engine.command("!dm scene create Gate | An old gate")
        call = SimpleNamespace(
            id="call-1", type="function", function=SimpleNamespace(
                name="update_character_gold", arguments=json.dumps({"character": "Aria", "gold_change": 25}),
            ),
        )
        response = SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(tool_calls=[call]))],
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=1, total_tokens=6),
        )
        final = SimpleNamespace(
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="Done.", tool_calls=[]))],
            usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1, total_tokens=3),
        )
        client = FakeClient(FakeStream())
        with patch.object(client, "create", side_effect=[FakeStream(), response, final]) as create:
            self.assertEqual(engine.story("Find coins", client, lambda _: None), "The gate opens.")
        self.assertEqual(create.call_args.kwargs["tool_choice"], "none")
        self.assertEqual(engine.state.players[1].gold, 25)
        self.assertEqual(engine.telemetry.calls, 3)
        self.assertTrue(any("gold is now 25" in item["content"] for item in engine.visible_chat()))
        engine.is_dm = False
        self.assertFalse(any("gold is now 25" in item["content"] for item in engine.visible_chat()))
        engine.save()
        self.assertEqual(self.engine().state.players[1].gold, 25)

    def test_tracking_failure_does_not_commit_story_or_state(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm tracking on")
        engine.command("!dm scene create Gate | An old gate")
        response = SimpleNamespace(choices=[], usage=None)
        client = FakeClient(FakeStream())
        with patch.object(client, "create", side_effect=[FakeStream(), response]):
            with self.assertRaisesRegex(ValueError, "tracking response|Tracking response"):
                engine.story("Look around", client, lambda _: None)
        self.assertEqual(engine.history, [])
        self.assertEqual(engine.state.players[1].gold, 0)

    def test_tracking_uses_gold_fallback_when_initial_batch_misses_it(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm tracking on")
        engine.command("!dm scene create Gate | An old gate")
        empty = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(tool_calls=[]),
        )], usage=None)
        gold = SimpleNamespace(type="function", function=SimpleNamespace(
            name="update_character_gold", arguments=json.dumps({"character": "Aria", "gold_change": 10}),
        ))
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="tool_calls", message=SimpleNamespace(tool_calls=[gold]),
        )], usage=None)
        client = FakeClient(None)
        with patch.object(client, "create", side_effect=[FakeStream(), empty, response]) as create:
            engine.story("Take the coins", client, lambda _: None)
        self.assertEqual(engine.state.players[1].gold, 10)
        self.assertEqual(create.call_count, 3)
        self.assertIn("gold ledger", str(create.call_args.kwargs["messages"]))

    def test_tracking_rejects_extra_tool_round_without_committing(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm tracking on")
        engine.command("!dm scene create Gate | An old gate")
        call = SimpleNamespace(id="one", type="function", function=SimpleNamespace(
            name="update_character_gold", arguments=json.dumps({"character": "Aria", "gold_change": 10}),
        ))
        tools = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[call]),
        )], usage=None)
        client = FakeClient(None)
        with patch.object(client, "create", side_effect=[FakeStream(), tools, tools]):
            with self.assertRaisesRegex(ValueError, "additional tool calls"):
                engine.story("Take the coins", client, lambda _: None)
        self.assertEqual(engine.state.players[1].gold, 0)
        self.assertEqual(engine.history, [])

    def test_tracking_scene_selection_requires_location_and_is_transactional(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm tracking on")
        client = FakeClient(None)

        def selection(status, name, description):
            call = SimpleNamespace(type="function", function=SimpleNamespace(
                name="select_current_scene",
                arguments=json.dumps({"status": status, "name": name, "description": description}),
            ))
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="tool_calls", message=SimpleNamespace(tool_calls=[call]),
            )], usage=None)

        client.stream = selection("unknown", None, None)
        self.assertIn("Where does this action take place", engine.story("Look around", client, lambda _: None))
        self.assertEqual(engine.history, [])
        self.assertEqual(engine.state.scenes, {})
        tracking = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(tool_calls=[]),
        )], usage=None)
        with patch.object(client, "create", side_effect=[
            selection("new", "Tavern", "A busy tavern"), FakeStream(), tracking,
        ]):
            engine.story("Enter the tavern", client, lambda _: None)
        self.assertIn("tavern", engine.state.active_scenes)
        self.assertEqual(engine.telemetry.calls, 3)

        other = self.engine()
        other.command(CREATE)
        other.command("!dm tracking on")
        with patch.object(client, "create", side_effect=[
            selection("new", "Tower", "A tall tower"), FakeStream(), SimpleNamespace(choices=[], usage=None),
        ]):
            with self.assertRaisesRegex(ValueError, "tracking response|Tracking response"):
                other.story("Enter the tower", client, lambda _: None)
        self.assertEqual(other.state.scenes, {})
        self.assertEqual(other.history, [])

    def test_history_rewrite_uses_shared_validation_and_requires_confirmation(self):
        engine = self.engine()
        engine.history = [{"role": "assistant", "content": "The door is red."}]
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=json.dumps({"revisions": [{"index": 1, "content": "The door is blue."}]})),
        )])
        client = FakeClient(response)
        self.assertTrue(engine.requires_model("!dm history rewrite Make the door blue"))
        preview = engine.model_command("!dm history rewrite Make the door blue", client, lambda _: None)
        self.assertIn("The door is blue.", preview)
        self.assertEqual(engine.history[0]["content"], "The door is red.")
        engine.command("!dm history rewrite confirm")
        self.assertEqual(engine.history[0]["content"], "The door is blue.")
        self.assertFalse(self.storage.session.exists())
        engine.save()
        self.assertEqual(self.engine().history[0]["content"], "The door is blue.")

        client.stream.choices[0].message.content = json.dumps(
            {"revisions": [{"index": 1, "content": "The door is green."}]}
        )
        engine.model_command("!dm history rewrite Change the door", client, lambda _: None)
        engine.history.append({"role": "user", "content": "New action"})
        with self.assertRaisesRegex(ValueError, "changed"):
            engine.command("!dm history rewrite confirm")

    def test_history_show_uses_the_saved_history(self):
        engine = self.engine()
        engine.history = [{"role": "assistant", "content": "The door opens."}]
        engine.command("!dm history save")
        engine.history.append({"role": "assistant", "content": "Unsaved scene."})
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content="The party found a door."),
        )])
        client = FakeClient(response)
        result = engine.model_command("!dm history show", client, lambda _: None)
        self.assertIn("The door opens.", result)
        self.assertIn("The party found a door.", result)
        self.assertNotIn("Unsaved scene.", str(client.messages))

    def test_direct_and_event_commands_update_only_after_success(self):
        engine = self.engine()
        engine.command(CREATE)
        call = SimpleNamespace(type="function", function=SimpleNamespace(
            name="update_character_profile",
            arguments=json.dumps({"character": "Aria", "field": "background", "value": "A scout"}),
        ))
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[call]),
        )])
        client = FakeClient(response)
        engine.model_command("!dm direct Change Aria's background", client, lambda _: None)
        self.assertEqual(engine.state.players[1].background, "A scout")
        self.assertEqual(engine.history, [])
        engine.history.append({"role": "assistant", "content": "The door is red."})
        client.stream = SimpleNamespace(choices=[])
        with self.assertRaisesRegex(ValueError, "incomplete"):
            engine.model_command("!dm events overwrite The door is blue", client, lambda _: None)
        self.assertEqual(engine.state.event_overrides, [])
        self.assertEqual(engine.history[0]["content"], "The door is red.")
        client.stream = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content="The door is blue."),
        )])
        engine.model_command("!dm events overwrite The door is blue", client, lambda _: None)
        self.assertEqual(engine.state.event_overrides[0].instructions, "The door is blue")
        self.assertEqual(engine.history[0]["content"], "The door is blue.")
        self.assertIn("The door is blue", engine.command("!dm events list"))
        engine.command("!dm events remove 1")
        self.assertEqual(engine.state.event_overrides, [])

    def test_review_commands_stage_until_save_and_include_approved_context(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm generated add lore | Starfall | A bright star fell.")
        entry = next(iter(engine.review_changes))
        engine.command(f"!dm generated review lore | {entry} | approve")
        self.assertIn("Starfall", engine.command("!dm generated list lore approved"))
        self.assertEqual(list_entries(self.paths.dynamic, "lore"), [])
        client = FakeClient(FakeStream())
        engine.story("Investigate Starfall", client, lambda _: None)
        self.assertIn("A bright star fell.", str(client.messages))
        engine.save()
        self.assertEqual(list_entries(self.paths.dynamic, "lore")[0]["status"], "approved")
        self.assertEqual(self.engine().review_changes, {})

    def test_auto_capture_stages_new_content_without_writing_before_save(self):
        engine = self.engine()
        engine.command(CREATE)
        capture = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=json.dumps({"items": [
                {"kind": "locations", "name": "East Gate", "content": "An old gate."},
                {"kind": "locations", "name": "East Gate", "content": "An old gate."},
            ]})),
        )], usage=None)
        client = FakeClient(None)
        with patch.dict(os.environ, {"AUTO_CAPTURE_GENERATED": "true"}), \
             patch.object(client, "create", side_effect=[FakeStream(), capture]):
            engine.story("Look around", client, lambda _: None)
        self.assertEqual(len(engine.review_changes), 1)
        self.assertEqual(list_entries(self.paths.dynamic, "locations"), [])
        self.assertTrue(any("Queued 1" in entry["content"] for entry in engine.visible_chat()))
        engine.is_dm = False
        self.assertFalse(any("Queued 1" in entry["content"] for entry in engine.visible_chat()))
        engine.save()
        self.assertEqual(list_entries(self.paths.dynamic, "locations")[0]["source"], "model")

    def test_review_save_rejects_changes_made_by_another_frontend(self):
        entry = add_entry(self.paths.dynamic, "lore", "Starfall", "A bright star fell.")
        engine = self.engine()
        engine.command(f"!dm generated review lore | {entry['id']} | approve")
        review_entry(self.paths.dynamic, "lore", entry["id"], "rejected")
        with self.assertRaisesRegex(ValueError, "changed on disk"):
            engine.save()
        self.assertEqual(list_entries(self.paths.dynamic, "lore")[0]["status"], "rejected")
        self.assertFalse(self.storage.session.exists())

    def test_ooc_proposals_are_confirmed_atomically_and_reject_stale_state(self):
        engine = self.engine()
        engine.command(CREATE)
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content=json.dumps({
                "reply": "I can update Aria.",
                "actions": [{"kind": "character", "target": "Aria", "field": "gold", "value": 20}],
            })),
        )])
        client = FakeClient(response)
        self.assertIn("confirm", engine.model_command("!dm instruct Give Aria 20 gold", client, lambda _: None))
        self.assertEqual(engine.state.players[1].gold, 0)
        engine.command("!dm ooc confirm")
        self.assertEqual(engine.state.players[1].gold, 20)
        self.assertIn("Give Aria 20 gold", engine.state.ooc_comments)
        engine.model_command("!dm instruct Give Aria 20 gold", client, lambda _: None)
        engine.command("!character inventory add Rope")
        with self.assertRaisesRegex(ValueError, "changed"):
            engine.command("!dm ooc confirm")
        self.assertEqual(engine.state.players[1].gold, 20)

    def test_ooc_event_and_history_rewrites_preview_before_commit(self):
        engine = self.engine()
        engine.history = [{"role": "assistant", "content": "The door is red."}]
        client = FakeClient(None)

        def response(content):
            return SimpleNamespace(choices=[SimpleNamespace(
                finish_reason="stop", message=SimpleNamespace(content=content),
            )])

        def proposal(command):
            return response(json.dumps({"reply": "Proposed.", "actions": [
                {"kind": "command", "command": command},
            ]}))

        with patch.object(client, "create", side_effect=[
            proposal("!dm events overwrite Make the door blue"), response("The door is blue."),
        ]):
            preview = engine.model_command("!dm instruct Make the door blue", client, lambda _: None)
        self.assertIn("The door is blue.", preview)
        self.assertEqual(engine.history[0]["content"], "The door is red.")
        self.assertEqual(engine.state.event_overrides, [])
        engine.command("!dm ooc confirm")
        self.assertEqual(engine.history[0]["content"], "The door is blue.")
        self.assertIn("Make the door blue", engine.state.ooc_comments)
        self.assertEqual(engine.state.event_overrides[0].instructions, "Make the door blue")

        with patch.object(client, "create", side_effect=[
            proposal("!dm history rewrite Make the door green"),
            response(json.dumps({"revisions": [{"index": 1, "content": "The door is green."}]})),
        ]):
            preview = engine.model_command("!dm instruct Make the door green", client, lambda _: None)
        self.assertIn("The door is green.", preview)
        self.assertEqual(engine.history[0]["content"], "The door is blue.")
        engine.command("!dm ooc confirm")
        self.assertEqual(engine.history[0]["content"], "The door is green.")

        response_mixed = response(json.dumps({"reply": "Proposed.", "actions": [
            {"kind": "command", "command": "!dm history clear"},
            {"kind": "command", "command": "!dm notes set New notes"},
        ]}))
        with patch.object(client, "create", return_value=response_mixed):
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                engine.model_command("!dm instruct Reset and add notes", client, lambda _: None)
        self.assertEqual(engine.history[0]["content"], "The door is green.")
        self.assertIsNone(engine.ooc_proposal)

    def test_act_uses_target_without_changing_selected_character(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm character create 7 | Borin | fighter | 10 10 10 10 10 10 | A guard | Dwarf | Soldier")
        client = FakeClient(FakeStream())
        self.assertTrue(engine.requires_model("!dm act Borin | Open the door"))
        engine.model_command("!dm act Borin | Open the door", client, lambda _: None)
        self.assertEqual(engine.player_id, 1)
        self.assertEqual(engine.history[0]["content"], "Borin: Open the door")

    def test_generated_image_is_validated_private_and_manually_saved(self):
        engine = self.engine()
        path = self.campaign / "generated.png"
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        self.assertTrue(image.save(str(path)))
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            images=[{"image_url": {"url": "data:image/png;base64," + data}}],
        ))])
        engine.model_command("!dm image a fortress", FakeClient(response), lambda _: None)
        self.assertEqual(engine.state.images[0]["description"], "a fortress")
        self.assertFalse(engine.public_image)
        self.assertFalse(self.storage.session.exists())
        engine.save()
        self.assertEqual(self.engine().state.images[0]["data"], data)
        engine.model_command("!dm direct Please draw an image of the fortress", FakeClient(response), lambda _: None)
        self.assertFalse(engine.public_image)
        self.assertIn("fortress", engine.state.images[0]["description"])

    def test_player_image_request_excludes_dm_information_and_shares_result(self):
        engine = self.engine(is_dm=False)
        engine.notes = "SECRET DM NOTE"
        engine.state.instructions.append("SECRET INSTRUCTION")
        engine.record_chat("notice", "SECRET DM CHAT", dm_only=True)
        engine.record_chat("assistant", "The gate opens.")
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        path = self.campaign / "generated.png"
        self.assertTrue(image.save(str(path)))
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        client = FakeClient(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            images=[{"image_url": {"url": "data:image/png;base64," + data}}],
        ))]))
        request = "Please show me an image of the gate"
        self.assertTrue(engine.requires_model(request))
        engine.model_command(request, client, lambda _: None)
        self.assertTrue(engine.public_image)
        self.assertNotIn("SECRET", str(client.messages))
        self.assertIn("The gate opens.", str(client.messages))
        self.assertEqual(engine.history, [])
        with self.assertRaises(PermissionError):
            engine.model_command("!dm image a fortress", client, lambda _: None)

    def test_command_model_selection_and_literal_angle_brackets_in_chat(self):
        engine = self.engine()
        window = MainWindow(engine)
        with patch.dict(os.environ, {"OPENROUTER_PLANNING_MODEL": "test/planner"}):
            window.submit("!dm model planning")
        self.assertEqual(window.model.currentText(), "test/planner")
        window.submit("!dm character help")
        window.submit("!help")
        visible = window.narrative.history.toPlainText()
        self.assertIn("<name or ID>", visible)
        self.assertIn("!help", visible)
        engine.dirty = False
        window.close()

    def test_create_campaign_and_reject_existing_directory(self):
        created = DesktopStorage.create(Path(self.temp.name), "New Campaign")
        self.assertTrue(created.paths.base_canon.is_dir())
        self.assertTrue(created.paths.dynamic.is_dir())
        with self.assertRaises(FileExistsError):
            DesktopStorage.create(Path(self.temp.name), "New Campaign")
        with self.assertRaises(ValueError):
            DesktopStorage.create(Path(self.temp.name), "../outside")

    def test_campaign_commands_switch_without_silently_discarding_changes(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm campaign create Second")
        with self.assertRaisesRegex(ValueError, "discard"):
            engine.open_requested_campaign()
        second = engine.open_requested_campaign(discard=True)
        self.assertEqual(second.storage.campaign.name, "Second")
        self.assertFalse(second.state.players)
        second.command("!dm campaign load Campaign")
        loaded = second.open_requested_campaign()
        self.assertFalse(loaded.state.players)
        self.assertIn("Second", loaded.command("!dm campaign list"))
        with self.assertRaises(ValueError):
            loaded.command("!dm campaign load ../outside")
        loaded.command("!dm campaign load Missing")
        with self.assertRaisesRegex(ValueError, "does not exist"):
            loaded.open_requested_campaign()
        self.assertFalse((Path(self.temp.name) / "Missing").exists())
        with self.assertRaises(PermissionError):
            self.engine(is_dm=False).command("!dm campaign list")

    def test_campaign_snapshot_preserves_session_and_refuses_overwrite(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.record_chat("user", "Open the gate")
        engine.command("!dm campaign save Snapshot")
        snapshot = engine.open_requested_campaign()
        self.assertEqual(snapshot.state.players[1].name, "Aria")
        self.assertEqual(snapshot.previous_inputs(), ["Open the gate"])
        self.assertFalse(snapshot.dirty)
        engine.command("!dm campaign save Snapshot")
        with self.assertRaises(FileExistsError):
            engine.open_requested_campaign()
        self.assertEqual(self.engine().state.players, {})
        self.assertEqual(snapshot.storage.load()[0].players[1].name, "Aria")

    def test_campaign_load_does_not_silently_ignore_discord_saves(self):
        source = DesktopStorage.create(Path(self.temp.name), "Discord Campaign")
        source.paths.game_state.write_text(json.dumps({"55": GameStateManager().to_dict()}), encoding="utf-8")
        engine = self.engine()
        engine.command("!dm campaign load Discord Campaign")
        with self.assertRaisesRegex(ValueError, "Choose a session"):
            engine.open_requested_campaign()
        self.assertFalse(source.session.exists())

    def test_campaign_load_allows_discord_session_selection(self):
        source = DesktopStorage.create(Path(self.temp.name), "Discord Campaign")
        state = GameStateManager()
        state.create_player(123, "Borin", "fighter", [14, 12, 14, 10, 10, 10],
                            description="A guard", race="Dwarf", background="Soldier")
        source.paths.game_state.write_text(json.dumps({"55": state.to_dict()}), encoding="utf-8")
        engine = self.engine()
        window = MainWindow(engine)
        with patch("dm_app.ui.main_window.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Discard), \
             patch("dm_app.__main__.QInputDialog.getItem", return_value=("Import saved channel 55 (copy)", True)), \
             patch("dm_app.ui.main_window.QMessageBox.warning"):
            window.submit("!dm campaign load Discord Campaign")
        self.assertIn("Borin", window.sheet.name.text())
        self.assertTrue(window.engine.dirty)
        self.assertFalse(source.session.exists())
        window.engine.dirty = False
        window.close()

    def test_campaign_switch_prompts_and_refreshes_window(self):
        engine = self.engine()
        engine.command(CREATE)
        window = MainWindow(engine)
        with patch("dm_app.ui.main_window.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Cancel):
            window.submit("!dm campaign create Second")
        self.assertIs(window.engine, engine)
        self.assertFalse((Path(self.temp.name) / "Second").exists())
        with patch("dm_app.ui.main_window.QMessageBox.question",
                   return_value=QMessageBox.StandardButton.Save):
            window.submit("!dm campaign create Second")
        self.assertEqual(window.engine.storage.campaign.name, "Second")
        self.assertIn("Second", window.windowTitle())
        self.assertEqual(self.engine().state.players[1].name, "Aria")
        self.assertNotIn("Aria", window.sheet.name.text())
        window.close()

    def test_import_discord_session_preserves_source_and_legacy_characters(self):
        original = GameStateManager()
        original.create_player(123, "Aria", "fighter", [14, 12, 14, 10, 10, 10],
                               description="A guard", race="Human", background="Soldier")
        saved = original.to_dict()
        del saved["players"][0]["armour_class"]
        self.paths.game_state.write_text(json.dumps({"55": saved}), encoding="utf-8")
        self.paths.history.write_text(json.dumps({"55": [
            {"role": "user", "content": "Open the gate"},
            {"role": "assistant", "content": "It opens."},
        ]}), encoding="utf-8")
        original_bytes = self.paths.game_state.read_bytes()
        self.assertEqual(self.storage.discord_channels(), ["55"])
        state, history, warnings = self.storage.load_discord("55")
        self.assertEqual(state.players[123].name, "Aria")
        self.assertEqual(state.players[123].armour_class, 10)
        self.assertEqual(history[-1]["content"], "It opens.")
        self.assertTrue(warnings)
        self.assertFalse(self.storage.session.exists())
        self.assertEqual(self.paths.game_state.read_bytes(), original_bytes)
        with patch("dm_app.__main__.QInputDialog.getItem", return_value=("Import saved channel 55 (copy)", True)):
            session, selected_warnings = choose_session(self.storage)
        self.assertTrue(selected_warnings)
        engine = DesktopEngine(self.storage, is_dm=True, model="test/model", session=session)
        window = MainWindow(engine)
        self.assertIn("Aria", window.sheet.name.text())
        self.assertIn("It opens.", window.narrative.history.toPlainText())
        engine.save()
        self.assertEqual(self.paths.game_state.read_bytes(), original_bytes)
        self.assertEqual(self.engine().state.players[123].name, "Aria")
        window.close()

    def test_import_discord_session_includes_notes_snapshots_and_live_transcript(self):
        state = GameStateManager()
        state.create_player(123, "Aria", "fighter", [14, 12, 14, 10, 10, 10],
                            description="A guard", race="Human", background="Soldier")
        saved = [{"role": "assistant", "content": "The gate is closed."}]
        live = saved + [{"role": "user", "content": "Open the gate"}]
        self.paths.game_state.write_text(json.dumps({"55": state.to_dict()}), encoding="utf-8")
        self.paths.history.write_text(json.dumps({"55": saved}), encoding="utf-8")
        self.paths.notes.write_text(json.dumps({"55": "Secret DM note"}), encoding="utf-8")
        self.paths.saves.write_text(json.dumps({"55": {
            "counter": 1, "saves": {"1": {"saved_at": "today", "history": saved}},
        }}), encoding="utf-8")
        self.paths.runtime.write_text(json.dumps({"55": {"transcript": live}}), encoding="utf-8")
        with patch("dm_app.__main__.QInputDialog.getItem", return_value=("Import saved channel 55 (copy)", True)):
            session, _ = choose_session(self.storage)
        engine = DesktopEngine(self.storage, is_dm=True, model="test/model", session=session)
        self.assertEqual(engine.notes, "Secret DM note")
        self.assertEqual(engine.history, live)
        self.assertEqual(engine.history_saves, [saved])
        engine.save()
        loaded = self.engine()
        self.assertEqual(loaded.notes, "Secret DM note")
        self.assertEqual(loaded.history_saves, [saved])
        self.assertEqual(loaded.history, live)
        self.assertEqual(json.loads(self.paths.runtime.read_text(encoding="utf-8"))["55"]["transcript"], live)

    def test_import_canon_character_sheet(self):
        path = self.paths.base_canon / "characters" / "pcs" / "aria.json"
        path.write_text(json.dumps({
            "name": "Aria", "class": "fighter", "scores": [14, 12, 14, 10, 10, 10],
            "description": "A guard", "race": "Human", "background": "Soldier",
            "health": 125, "inventory": ["Sword"], "learned_abilities": ["Custom skill"],
        }), encoding="utf-8")
        state = self.storage.load_character_sheets()
        player = next(iter(state.players.values()))
        self.assertEqual(player.health, 125)
        self.assertEqual(player.max_health, 125)
        self.assertEqual(player.inventory, ["Sword"])
        self.assertEqual(player.learned_abilities, ["Custom skill"])
        self.assertFalse(self.storage.session.exists())
        with patch("dm_app.__main__.QInputDialog.getItem",
                   return_value=("Import BaseCanon character sheets (copy)", True)):
            session, warnings = choose_session(self.storage)
        self.assertEqual(warnings, [])
        window = MainWindow(DesktopEngine(self.storage, is_dm=False, model="test/model", session=session))
        self.assertIn("Aria", window.sheet.name.text())
        window.engine.dirty = False
        window.close()

    def test_dm_character_import_preview_detects_changes_and_is_manual(self):
        path = self.paths.base_canon / "characters" / "pcs" / "borin.json"
        data = {
            "name": "Borin", "class": "fighter", "scores": [14, 12, 14, 10, 10, 10],
            "description": "A guard", "race": "Dwarf", "background": "Soldier",
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm party add Aria")
        engine.command("!dm character import Aria | borin.json")
        data["description"] = "A veteran"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            engine.command("!dm character import 1 | borin.json | confirm")
        self.assertEqual(engine.state.players[1].name, "Aria")
        engine.command("!dm character import 1 | borin.json")
        engine.command("!dm character import 1 | borin.json | confirm")
        self.assertEqual(engine.state.players[1].name, "Borin")
        self.assertFalse(engine.state.party)
        self.assertFalse(self.storage.session.exists())
        engine.save()
        self.assertEqual(self.engine().state.players[1].name, "Borin")

    def test_dm_import_extracts_equipment_before_replacement_preview(self):
        path = self.paths.base_canon / "characters" / "pcs" / "borin.json"
        data = {
            "name": "Borin", "class": "fighter", "scores": [14, 12, 14, 10, 10, 10],
            "description": "Carries a brass key", "race": "Dwarf", "background": "Soldier",
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        engine = self.engine()
        engine.command(CREATE)
        response = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content='{"additions":["brass key"],"replacements":[]}'),
        )])
        client = FakeClient(response)
        preview = engine.model_command("!dm character import Aria | borin.json", client, lambda _: None)
        self.assertIn("brass key", preview)
        self.assertEqual(engine.state.players[1].name, "Aria")
        engine.command("!dm character import 1 | borin.json | confirm")
        self.assertIn("brass key", engine.state.players[1].inventory)

        data["inventory"] = ["Rope"]
        path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(client, "create") as create:
            engine.model_command("!dm character import 2 | borin.json", client, lambda _: None)
        create.assert_not_called()
        self.assertEqual(engine.state.players[2].inventory, ["Rope"])

    def test_desktop_background_accepts_5000_and_rejects_5001(self):
        engine = self.engine(is_dm=False)
        window = MainWindow(engine)
        prefix = "!character create Aria | fighter | 14 12 14 10 10 10 | A guard | Human | "
        window.narrative.entry.setText(prefix + "b" * 5001)
        QTest.keyClick(window.narrative.entry, Qt.Key.Key_Return)
        self.assertIn("5000", window.notice)
        self.assertFalse(engine.state.players)
        client = FakeClient(SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content='{"additions":[],"replacements":[]}'),
        )]))

        class ClientContext:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return client

            def __exit__(self, *_args):
                return False

        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}), \
             patch("dm_app.ui.bridge.OpenAI", ClientContext):
            loop = QEventLoop()
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(loop.quit)
            window.bridge.finished.connect(loop.quit)
            window.narrative.entry.setText(prefix + "b" * 5000)
            QTest.keyClick(window.narrative.entry, Qt.Key.Key_Return)
            timer.start(5000)
            loop.exec()
            timer.stop()
            self.assertIsNone(window.bridge.thread)
        self.assertEqual(len(engine.state.players[1].background), 5000)
        engine.save()
        window.close()
        self.assertEqual(len(self.engine(is_dm=False).state.players[1].background), 5000)

    def test_imported_character_background_limit(self):
        path = self.paths.base_canon / "characters" / "pcs" / "aria.json"
        data = {
            "name": "Aria", "class": "fighter", "scores": [14, 12, 14, 10, 10, 10],
            "description": "A guard", "race": "Human", "background": "b" * 5000,
        }
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.storage.load_character_sheets().players[1].background), 5000)
        data["background"] += "b"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "5000"):
            self.storage.load_character_sheets()

    def test_import_legacy_files_rejects_bad_history_without_writing(self):
        state = GameStateManager()
        legacy_state = self.paths.dynamic / "game_state.json"
        legacy_history = self.paths.dynamic / "campaign_history.json"
        legacy_state.write_text(json.dumps({"55": state.to_dict()}), encoding="utf-8")
        legacy_history.write_text(json.dumps({"55": [{"role": "system", "content": "not a turn"}]}), encoding="utf-8")
        self.assertEqual(self.storage.discord_channels(), ["55"])
        with self.assertRaisesRegex(ValueError, "history"):
            self.storage.load_discord("55")
        self.assertFalse(self.storage.session.exists())
        self.assertFalse(self.paths.game_state.exists())

    def test_startup_offers_open_and_create(self):
        open_button, new_button, cancel_button = object(), object(), object()
        with patch("dm_app.__main__.QMessageBox") as message, \
             patch("dm_app.__main__.QFileDialog.getExistingDirectory", return_value=str(self.campaign)):
            dialog = message.return_value
            dialog.addButton.side_effect = [open_button, new_button, cancel_button]
            dialog.clickedButton.return_value = open_button
            selected = choose_campaign(Path(self.temp.name))
        self.assertEqual(selected.campaign, self.campaign)
        with patch("dm_app.__main__.QMessageBox") as message, \
             patch("dm_app.__main__.QInputDialog.getText", return_value=("Created", True)):
            dialog = message.return_value
            dialog.addButton.side_effect = [open_button, new_button, cancel_button]
            dialog.clickedButton.return_value = new_button
            created = choose_campaign(Path(self.temp.name))
        self.assertTrue(created.paths.base_canon.is_dir())

    def test_selecting_import_requires_confirmation_before_replacing_desktop(self):
        original = self.engine()
        original.command(CREATE)
        original.save()
        saved = self.storage.session.read_bytes()
        self.paths.game_state.write_text(json.dumps({"55": original.state.to_dict()}), encoding="utf-8")
        with patch("dm_app.__main__.QInputDialog.getItem", side_effect=[
            ("Import saved channel 55 (copy)", True), ("Continue desktop session", True),
        ]), patch("dm_app.__main__.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
            selection = choose_session(self.storage)
        self.assertEqual(selection, (None, []))
        self.assertEqual(self.storage.session.read_bytes(), saved)

    def test_streaming_and_failed_request_are_transactional(self):
        engine = self.engine(is_dm=False)
        engine.command(CREATE)
        stream = FakeStream()
        client = FakeClient(stream)
        chunks = []
        engine.command("!roll strength")
        self.assertEqual(engine.story("Open it", client, chunks.append), "The gate opens.")
        self.assertEqual(chunks, ["The gate ", "opens."])
        self.assertTrue(stream.closed)
        self.assertEqual(engine.telemetry.total_tokens, 10)
        self.assertEqual(len(engine.history), 3)
        failed = FakeStream(fail=True)
        with self.assertRaisesRegex(RuntimeError, "Connection lost"):
            engine.story("Look inside", FakeClient(failed), lambda _: None)
        self.assertTrue(failed.closed)
        self.assertEqual(len(engine.history), 3)
        self.assertEqual(engine.telemetry.calls, 1)

    def test_player_model_context_omits_dm_scene_data(self):
        dm = self.engine()
        dm.command(CREATE)
        dm.command("!dm scene create Hidden vault | Secret")
        dm.command("!dm entity create Secret monster | Secret")
        dm.command("!dm scene enter Hidden vault | Secret monster")
        dm.save()
        player = self.engine(is_dm=False)
        client = FakeClient(FakeStream())
        player.story("Look around", client, lambda _: None)
        self.assertNotIn("Secret monster", str(client.messages))
        self.assertNotIn("Hidden vault", str(client.messages))

    def test_player_window_does_not_construct_dm_panels(self):
        engine = self.engine(is_dm=False)
        engine.command(CREATE)
        window = MainWindow(engine)
        docks = [dock.windowTitle() for dock in window.findChildren(QDockWidget)]
        self.assertNotIn("Campaign Browser", docks)
        self.assertNotIn("Model Usage", docks)
        self.assertTrue(window.scene.table.isHidden())
        self.assertTrue(window.scene.image_button.isHidden())
        self.assertFalse(hasattr(window, "canon"))
        engine.dirty = False
        window.close()

    def test_input_history_navigation_restores_unsent_draft(self):
        engine = self.engine(is_dm=False)
        window = MainWindow(engine)
        entry = window.narrative.entry
        for text in ("!help", "!roll strength"):
            entry.setText(text)
            QTest.keyClick(entry, Qt.Key.Key_Return)
        entry.setText("unfinished action")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!roll strength")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!help")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!help")
        QTest.keyClick(entry, Qt.Key.Key_Down)
        self.assertEqual(entry.text(), "!roll strength")
        QTest.keyClick(entry, Qt.Key.Key_Down)
        self.assertEqual(entry.text(), "unfinished action")
        QTest.keyClick(entry, Qt.Key.Key_Down)
        self.assertEqual(entry.text(), "unfinished action")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        QTest.keyClick(entry, Qt.Key.Key_Return)
        self.assertEqual(entry.text(), "")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!roll strength")
        self.assertEqual(len([turn for turn in engine.chat_history if turn["role"] == "user"]), 3)
        engine.dirty = False
        window.close()

    def test_saved_input_history_does_not_expose_dm_entries_to_players(self):
        player = self.engine(is_dm=False)
        player_window = MainWindow(player)
        player_window.submit("!help")
        player.save()
        player_window.close()
        dm = self.engine(is_dm=True)
        dm_window = MainWindow(dm)
        dm_window.submit("!dm scene create Secret | Hidden")
        dm.save()
        dm_window.close()
        restored_player = self.engine(is_dm=False)
        player_window = MainWindow(restored_player)
        entry = player_window.narrative.entry
        self.assertNotIn("!dm scene create", player_window.narrative.history.toPlainText())
        self.assertNotIn("Secret", player_window.narrative.history.toPlainText())
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!help")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!help")
        player_window.close()
        restored_dm = self.engine(is_dm=True)
        dm_window = MainWindow(restored_dm)
        entry = dm_window.narrative.entry
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!dm scene create Secret | Hidden")
        QTest.keyClick(entry, Qt.Key.Key_Up)
        self.assertEqual(entry.text(), "!help")
        self.assertIn("!dm scene create Secret | Hidden", dm_window.narrative.history.toPlainText())
        dm_window.close()

    def test_chat_keeps_commands_errors_and_rolls_after_saving(self):
        engine = self.engine(is_dm=False)
        engine.command(CREATE)
        window = MainWindow(engine)
        window.submit("!help")
        window.submit("!unknown")
        window.submit("!roll strength")
        text = window.narrative.history.toPlainText()
        self.assertIn("!help", text)
        self.assertIn("Commands:", text)
        self.assertIn("!unknown", text)
        self.assertIn("Unknown desktop command", text)
        self.assertIn("!roll strength", text)
        self.assertIn("rolled strength", text)
        self.assertEqual([turn["role"] for turn in engine.history], ["event"])
        engine.save()
        window.close()
        loaded = self.engine(is_dm=False)
        restored = MainWindow(loaded)
        self.assertEqual(restored.narrative.history.toPlainText(), text)
        restored.close()

    def test_legacy_sessions_keep_chat_without_guessing_input_history(self):
        self.storage.directory.mkdir()
        for version in (1, 2):
            with self.subTest(version=version):
                data = {
                    "version": version, "state": GameStateManager().to_dict(),
                    "history": [{"role": "user", "content": "Aria: Hello"},
                                {"role": "assistant", "content": "Welcome."}],
                }
                if version == 2:
                    data["public_image"] = False
                self.storage.session.write_text(json.dumps(data), encoding="utf-8")
                engine = self.engine(is_dm=False)
                window = MainWindow(engine)
                self.assertIn("Aria: Hello", window.narrative.history.toPlainText())
                self.assertIn("Welcome.", window.narrative.history.toPlainText())
                QTest.keyClick(window.narrative.entry, Qt.Key.Key_Up)
                self.assertEqual(window.narrative.entry.text(), "")
                engine.save()
                window.close()
                reopened = MainWindow(self.engine(is_dm=False))
                self.assertIn("Welcome.", reopened.narrative.history.toPlainText())
                reopened.close()

    def test_bad_chat_visibility_is_rejected(self):
        engine = self.engine()
        window = MainWindow(engine)
        window.submit("!help")
        engine.save()
        window.close()
        data = json.loads(self.storage.session.read_text(encoding="utf-8"))
        data["chat_history"][0]["visibility"] = "invalid"
        self.storage.session.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "chat history"):
            self.engine()

    def test_dm_commands_in_chat_are_not_sent_to_the_model(self):
        engine = self.engine()
        engine.command(CREATE)
        window = MainWindow(engine)
        window.submit("!dm scene create Hidden vault | Secret")
        client = FakeClient(FakeStream())
        engine.story("Look around", client, lambda _: None)
        self.assertNotIn("Hidden vault", str(client.messages))
        self.assertNotIn("Secret", str(client.messages))
        engine.dirty = False
        window.close()

    def test_model_choices_ignore_empty_and_duplicate_settings(self):
        settings = {
            "OPENROUTER_MODEL": "test/model",
            "OPENROUTER_PLANNING_MODEL": "test/planner",
            "OPENROUTER_CONVERSATION_MODEL": "  ",
            "OPENROUTER_TOOL_MODEL": "test/planner",
            "OPENROUTER_IMAGE_MODEL": "",
        }
        with patch.dict(os.environ, settings):
            window = MainWindow(self.engine())
            self.assertEqual(
                [window.model.itemText(i) for i in range(window.model.count())],
                ["test/model", "test/planner"],
            )
            window.model.setEditText("custom/model")
            self.assertEqual(window.model.currentText(), "custom/model")
            window.close()

    def test_images_are_private_until_explicitly_shared(self):
        dm = self.engine()
        image_path = self.campaign / "map.png"
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        image.fill(0)
        self.assertTrue(image.save(str(image_path)))
        dm.set_image(image_path)
        self.assertFalse(dm.public_image)
        dm.set_image_public(True)
        dm.save()
        player = self.engine(is_dm=False)
        self.assertTrue(player.public_image)
        window = MainWindow(player)
        self.assertFalse(window.scene.image.pixmap().isNull())
        with self.assertRaises(PermissionError):
            player.set_image_public(False)
        window.close()
        dm.set_image(image_path)
        self.assertFalse(dm.public_image)

    def test_configured_models_are_selectable_and_used_for_requests(self):
        settings = {
            "OPENROUTER_MODEL": "test/model",
            "OPENROUTER_PLANNING_MODEL": "test/planner",
            "OPENROUTER_CONVERSATION_MODEL": "test/conversation",
            "OPENROUTER_TOOL_MODEL": "test/tool",
            "OPENROUTER_IMAGE_MODEL": "test/image",
            "OPENROUTER_API_KEY": "test-key",
        }
        client = FakeClient(FakeStream())

        class ClientContext:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return client

            def __exit__(self, *_args):
                return False

        with patch.dict(os.environ, settings), patch("dm_app.ui.bridge.OpenAI", ClientContext):
            engine = self.engine()
            engine.command(CREATE)
            window = MainWindow(engine)
            models = [window.model.itemText(i) for i in range(window.model.count())]
            self.assertEqual(models, ["test/model", "test/planner", "test/conversation", "test/tool", "test/image"])
            for model in models:
                with self.subTest(model=model):
                    window.model.setCurrentText(model)
                    loop = QEventLoop()
                    timer = QTimer()
                    timer.setSingleShot(True)
                    timer.timeout.connect(loop.quit)
                    window.bridge.finished.connect(loop.quit)
                    window.submit("Open it")
                    timer.start(5000)
                    loop.exec()
                    timer.stop()
                    window.bridge.finished.disconnect(loop.quit)
                    self.assertIsNone(window.bridge.thread)
                    self.assertEqual(client.requested_model, model)
            engine.dirty = False
            window.close()

    def test_player_can_change_portrait_and_save_it(self):
        engine = self.engine(is_dm=False)
        window = MainWindow(engine)
        self.assertFalse(window.sheet.portrait_button.isEnabled())
        engine.command(CREATE)
        engine.command("!character create Borin | fighter | 14 12 14 10 10 10 | A guard | Dwarf | Soldier")
        window.refresh()
        window.sheet.selector.setCurrentIndex(window.sheet.selector.findData(1))
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        image.fill(0)
        for suffix in ("png", "jpg", "webp"):
            with self.subTest(format=suffix):
                path = self.campaign / f"portrait.{suffix}"
                self.assertTrue(image.save(str(path)))
                with patch("dm_app.ui.main_window.QFileDialog.getOpenFileName", return_value=(str(path), "")):
                    window.sheet.portrait_button.click()
                self.assertFalse(window.sheet.portrait.pixmap().isNull())
                self.assertFalse(engine.state.players[2].image)
                self.assertTrue(engine.dirty)
                engine.save()
                self.assertEqual(self.engine(is_dm=False).state.players[1].image, engine.state.players[1].image)
        previous = engine.state.players[1].image
        bad_path = self.campaign / "bad.png"
        bad_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        with patch("dm_app.ui.main_window.QFileDialog.getOpenFileName", return_value=(str(bad_path), "")), \
             patch("dm_app.ui.main_window.QMessageBox.warning") as warning:
            window.sheet.portrait_button.click()
        warning.assert_called_once()
        self.assertEqual(engine.state.players[1].image, previous)
        self.assertFalse(engine.dirty)
        window.pending_action = "Busy"
        window.refresh()
        self.assertFalse(window.sheet.portrait_button.isEnabled())
        window.pending_action = ""
        window.close()

    def test_dm_can_set_or_clear_another_characters_portrait(self):
        engine = self.engine()
        engine.command(CREATE)
        engine.command("!dm character create 7 | Borin | fighter | 10 10 10 10 10 10 | A guard | Dwarf | Soldier")
        image = QImage(2, 2, QImage.Format.Format_RGB32)
        image.fill(0)
        path = self.campaign / "borin.png"
        self.assertTrue(image.save(str(path)))
        engine.command(f"!dm character image Borin | {path}")
        self.assertTrue(engine.state.players[7].image)
        self.assertFalse(engine.state.players[1].image)
        engine.save()
        self.assertTrue(self.engine().state.players[7].image)
        engine.command("!dm character image Borin | clear")
        self.assertFalse(engine.state.players[7].image)
        player = self.engine(is_dm=False)
        with self.assertRaises(PermissionError):
            player.set_portrait(path, player_id=7)
        with self.assertRaises(PermissionError):
            player.command(f"!dm character image Borin | {path}")

    def test_qt_bridge_runs_and_updates_window(self):
        engine = self.engine()
        engine.command(CREATE)
        window = MainWindow(engine)
        client = FakeClient(FakeStream())
        client.__enter__ = lambda: client

        class ClientContext:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return client

            def __exit__(self, *_args):
                return False

        loop = QEventLoop()
        window.bridge.finished.connect(loop.quit)
        with patch("dm_app.ui.bridge.OpenAI", ClientContext), patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            window.submit("Open it")
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
        self.assertIsNone(window.bridge.thread)
        self.assertEqual(engine.history[-1]["content"], "The gate opens.")
        self.assertIn("Tokens: 10", window.counter.text())
        text = window.narrative.history.toPlainText()
        self.assertEqual(text.count("Open it"), 1)
        self.assertEqual(text.count("The gate opens."), 1)
        engine.save()
        window.close()
        reopened = MainWindow(self.engine())
        self.assertEqual(reopened.narrative.history.toPlainText(), text)
        reopened.close()

    def test_qt_bridge_failure_restores_action(self):
        engine = self.engine()
        engine.command(CREATE)
        window = MainWindow(engine)
        client = FakeClient(FakeStream(fail=True, failure="Connection lost: test-key"))

        class ClientContext:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return client

            def __exit__(self, *_args):
                return False

        loop = QEventLoop()
        window.bridge.finished.connect(loop.quit)
        with patch("dm_app.ui.bridge.OpenAI", ClientContext), patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
            window.submit("Open it")
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
        self.assertIsNone(window.bridge.thread)
        self.assertEqual(window.narrative.entry.text(), "Open it")
        self.assertIn("turn was not saved", window.notice)
        self.assertEqual(engine.history, [])
        self.assertTrue(window.narrative.send.isEnabled())
        text = window.narrative.history.toPlainText()
        self.assertIn("Open it", text)
        self.assertIn("The gate", text)
        self.assertIn("Dungeon Master (incomplete)", text)
        self.assertIn("Connection lost", text)
        self.assertIn("[redacted]", text)
        self.assertNotIn("test-key", text)
        engine.save()
        self.assertNotIn("test-key", self.storage.session.read_text(encoding="utf-8"))
        window.close()
        reopened = MainWindow(self.engine())
        self.assertEqual(reopened.narrative.history.toPlainText(), text)
        reopened.close()

    def test_core_does_not_import_discord_or_qt(self):
        code = (
            "import sys; import dm_app.core.engine; "
            "assert not any(n == 'discord' or n.startswith(('PySide6', 'src.discord_frontend')) for n in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
