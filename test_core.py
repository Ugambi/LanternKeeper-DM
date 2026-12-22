import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openai import OpenAIError

from core.base_canon import CanonError, load_canon
from core.campaign_tracking import apply_model_tool, tracking_context
from core.campaign_data import prepare_campaign
from core.character_management import set_creation_character_field
from core.gamestate import GameStateManager, PendingCheck
from core.generated_capture import capture_generated
from core.review_content import add_entry, approved_context, list_entries, review_entry
from core.story_management import (
    DM_PERSONA, DM_RESPONSE_FORMAT, ROLL_FREQUENCY_PROMPTS, build_story_messages,
    propose_history_rewrite, repeats_recent_narrative,
)


class CoreTests(unittest.IsolatedAsyncioTestCase):
    def test_character_background_limit_across_creation_editing_and_loading(self):
        state = GameStateManager()
        player = state.create_player(
            1, "Aria", "fighter", [14, 12, 14, 10, 10, 10],
            description="A guard", race="Human", background="a" * 5000,
        )
        self.assertEqual(len(player.background), 5000)
        self.assertEqual(GameStateManager.from_dict(state.to_dict()).players[1].background, "a" * 5000)
        set_creation_character_field(player, "background", "b" * 5000)
        with self.assertRaisesRegex(ValueError, "5000"):
            set_creation_character_field(player, "background", "c" * 5001)
        self.assertEqual(player.background, "b" * 5000)
        with self.assertRaisesRegex(ValueError, "5000"):
            state.create_player(
                2, "Borin", "fighter", [14, 12, 14, 10, 10, 10],
                description="A guard", race="Dwarf", background="c" * 5001,
            )
        invalid = state.to_dict()
        invalid["players"][0]["background"] = "c" * 5001
        with self.assertRaisesRegex(ValueError, "5000"):
            GameStateManager.from_dict(invalid)
        with self.assertRaisesRegex(ValueError, "1000"):
            set_creation_character_field(player, "race", "r" * 1001)

    def test_model_background_edit_respects_limit_and_rolls_back(self):
        state = GameStateManager()
        player = state.create_player(
            1, "Aria", "fighter", [14, 12, 14, 10, 10, 10],
            description="A guard", race="Human", background="Soldier",
        )
        apply_model_tool(state, "update_character_profile", json.dumps({
            "character": "Aria", "field": "background", "value": "a" * 5000,
        }))
        with self.assertRaisesRegex(ValueError, "5000"):
            apply_model_tool(state, "update_character_profile", json.dumps({
                "character": "Aria", "field": "background", "value": "b" * 5001,
            }))
        self.assertEqual(player.background, "a" * 5000)

    def test_canon_metadata_is_loaded_and_private_files_are_never_sent(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            (paths.base_canon / "campaign.yaml").write_text(
                "name: Northlands\nsystem: 5e\ntone: hopeful\nsafety:\n  lines: [cruelty]\n",
                encoding="utf-8",
            )
            (paths.base_canon / "plot" / "secrets.md").write_text("The crown is cursed.", encoding="utf-8")
            (paths.base_canon / "characters" / "pcs" / "Aria.md").write_text(
                "\ufeff---\nvisibility: dm\n---\nAria is the queen.", encoding="utf-8",
            )
            messages = load_canon(paths.base_canon, "secrets Aria", [], "test/model")
            content = str(messages)
            self.assertIn("Northlands", content)
            self.assertIn("hopeful", content)
            self.assertNotIn("crown is cursed", content)
            self.assertNotIn("Aria is the queen", content)
            (paths.base_canon / "characters" / "pcs" / "Aria.md").write_text(
                "---\nvisibility: dm\nvisibility: public\n---\nAria is the queen.", encoding="utf-8",
            )
            with self.assertRaises(CanonError):
                load_canon(paths.base_canon, "Aria", [], "test/model")
            (paths.base_canon / "campaign.yaml").write_text("safety: [invalid]", encoding="utf-8")
            with self.assertRaises(CanonError):
                load_canon(paths.base_canon, "", [], "test/model")

    def test_approval_gates_generated_content_and_deltas_without_editing_canon(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            canon = paths.base_canon / "locations" / "sites" / "Tower.md"
            canon.write_text("A standing tower.", encoding="utf-8")
            npc = add_entry(paths.dynamic, "npcs", "Mira", "A traveling smith.")
            delta = add_entry(
                paths.dynamic, "deltas", "Tower fire", "The tower burned.",
                base=paths.base_canon, target="locations/sites/Tower.md",
            )
            with self.assertRaises(ValueError):
                add_entry(paths.dynamic, "deltas", "Hidden", "Revealed", base=paths.base_canon,
                          target="plot/secrets.md")
            self.assertEqual(approved_context(paths.dynamic, paths.base_canon, "Mira Tower", []), [])
            review_entry(paths.dynamic, "npcs", npc["id"], "approved")
            review_entry(paths.dynamic, "deltas", delta["id"], "approved", base=paths.base_canon)
            context = str(approved_context(paths.dynamic, paths.base_canon, "Mira Tower", []))
            self.assertIn("traveling smith", context)
            self.assertIn("tower burned", context)
            self.assertEqual(canon.read_text(encoding="utf-8"), "A standing tower.")
            review_entry(paths.dynamic, "npcs", npc["id"], "rejected")
            self.assertNotIn("traveling smith", str(approved_context(paths.dynamic, paths.base_canon, "Mira Tower", [])))
            self.assertEqual(list_entries(paths.dynamic, "npcs")[0]["status"], "rejected")
            canon.write_text("---\nvisibility: dm\n---\nA secret tower.", encoding="utf-8")
            with self.assertLogs("lanternkeeper", level="WARNING"):
                context = approved_context(paths.dynamic, paths.base_canon, "Tower", [])
            self.assertEqual(context, [])
            with self.assertRaises(ValueError):
                review_entry(paths.dynamic, "deltas", delta["id"], "approved", base=paths.base_canon)

    def test_review_context_prioritizes_newer_deltas_when_budget_is_full(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            canon = paths.base_canon / "locations" / "sites" / "Tower.md"
            canon.write_text("A tower.", encoding="utf-8")
            with patch("core.review_content.datetime") as clock:
                clock.now.side_effect = [
                    datetime(2026, 1, 1, 0, 0, second, tzinfo=timezone.utc) for second in range(3)
                ]
                for label in ("OLD", "MIDDLE", "NEW"):
                    entry = add_entry(
                        paths.dynamic, "deltas", label, label + ("x" * 3900),
                        base=paths.base_canon, target="locations/sites/Tower.md",
                    )
                    review_entry(paths.dynamic, "deltas", entry["id"], "approved", base=paths.base_canon)
            with self.assertLogs("lanternkeeper", level="WARNING"):
                context = str(approved_context(paths.dynamic, paths.base_canon, "Tower", []))
            self.assertNotIn("OLDxxx", context)
            self.assertIn("MIDDLExxx", context)
            self.assertIn("NEWxxx", context)
            self.assertLess(context.index("MIDDLExxx"), context.index("NEWxxx"))

    def test_campaign_layout_copies_existing_data_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            campaign = Path(directory) / "Campaign"
            legacy = campaign / "DynamicContent"
            legacy.mkdir(parents=True)
            (legacy / "game_state.json").write_text('{"saved": true}', encoding="utf-8")
            (legacy / "campaign_history.json").write_text('{"history": []}', encoding="utf-8")
            (legacy / "campaign_history copy.json").write_text('{"backup": []}', encoding="utf-8")
            paths = prepare_campaign(campaign)
            self.assertEqual(paths.game_state.read_text(encoding="utf-8"), '{"saved": true}')
            self.assertEqual(paths.history.read_text(encoding="utf-8"), '{"history": []}')
            self.assertEqual((paths.history.parent / "campaign_history copy.json").read_text(encoding="utf-8"),
                             '{"backup": []}')
            self.assertTrue((paths.base_canon / "characters" / "pcs").is_dir())
            self.assertTrue((paths.base_canon / "plot" / "secrets.md").is_file())
            self.assertTrue((paths.dynamic / "generated" / "npcs").is_dir())
            self.assertTrue((paths.dynamic / "deltas").is_dir())
            metadata = paths.base_canon / "campaign.yaml"
            metadata.write_text("name: Authored\n", encoding="utf-8")
            paths.game_state.write_text('{"new": true}', encoding="utf-8")
            prepare_campaign(campaign)
            self.assertEqual(metadata.read_text(encoding="utf-8"), "name: Authored\n")
            self.assertEqual(paths.game_state.read_text(encoding="utf-8"), '{"new": true}')
            self.assertEqual((legacy / "game_state.json").read_text(encoding="utf-8"), '{"saved": true}')
            paths.history.unlink()
            prepare_campaign(campaign)
            self.assertFalse(paths.history.exists())

    def test_existing_new_layout_wins_without_overwriting_legacy_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            campaign = Path(directory) / "Campaign"
            dynamic = campaign / "DynamicContent"
            (dynamic / "state").mkdir(parents=True)
            legacy = dynamic / "game_state.json"
            target = dynamic / "state" / "game_state.json"
            legacy.write_text('{"old": true}', encoding="utf-8")
            target.write_text('{"new": true}', encoding="utf-8")
            with self.assertLogs("lanternkeeper", level="WARNING"):
                prepare_campaign(campaign)
            self.assertEqual(legacy.read_text(encoding="utf-8"), '{"old": true}')
            self.assertEqual(target.read_text(encoding="utf-8"), '{"new": true}')

    def test_core_import_does_not_initialize_discord(self):
        env = os.environ.copy()
        for key in ("DISCORD_BOT_TOKEN", "DISCORD_TOKEN", "DISCORD_CHANNEL_ID", "OPENROUTER_API_KEY"):
            env.pop(key, None)
        code = (
            "import sys; import core.character_management, core.campaign_tracking, core.story_management; "
            "assert 'discord' not in sys.modules; "
            "assert not any(name.startswith('src.discord_frontend') for name in sys.modules)"
        )
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tracking_and_story_prompts_work_without_a_frontend(self):
        state = GameStateManager()
        player = state.create_player(
            1, "Aria", "fighter", [14, 12, 14, 10, 10, 10],
            description="A guard", race="Human", background="Soldier",
        )
        apply_model_tool(state, "update_character_gold", '{"character":"Aria","gold_change":5}')
        self.assertEqual(player.gold, 5)
        pending = PendingCheck("strength", "Open the gate", "Strength check: 15")
        state.pending_checks[1] = pending
        history = [DM_PERSONA.copy(), {"role": "user", "content": "Open the gate"}]
        messages = build_story_messages(
            history=history, context=[], model="test/model", state=state, actor_id=1,
            notes="The gate is old.", bypass_rules=False, tracking=False, exempt=False,
            pending=pending, resolving_roll=True, response_template=DM_RESPONSE_FORMAT,
            roll_frequency_prompts=ROLL_FREQUENCY_PROMPTS, tracking_format="",
            tracking_context=tracking_context,
        )
        self.assertEqual(messages[0], DM_PERSONA)
        self.assertIn("already been rolled", messages[1]["content"])
        self.assertTrue(any("Campaign notes:\nThe gate is old." == m["content"] for m in messages))
        self.assertTrue(any("Strength check: 15" in m["content"] for m in messages))
        self.assertEqual(messages[-1]["content"], "Resolve the current player's completed check.")

    def test_scene_reuse_detection_distinguishes_quotes_and_short_shared_phrases(self):
        phrase = (
            "The guards are busy arguing over a pile of stolen loot while their leader "
            "rummages through a battered chest in the corner."
        )
        history = [{"role": "assistant", "content": "Kaelith enters. " + phrase}]
        self.assertTrue(repeats_recent_narrative("Skitz enters. " + phrase.upper(), history, "I enter the mine"))
        self.assertFalse(repeats_recent_narrative("Skitz enters. " + phrase, history, "Please repeat your last response"))
        self.assertFalse(repeats_recent_narrative("Skitz finds a pile of stolen loot behind the chest.", history, "I enter"))
        self.assertFalse(repeats_recent_narrative(phrase, [{"role": "user", "content": phrase}], "I enter"))

    async def test_history_rewrite_uses_injected_client(self):
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"revisions":[{"index":1,"content":"The gate opens."}]}'),
            finish_reason="stop",
        )])
        create = AsyncMock(return_value=response)
        llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        history = [{"role": "assistant", "content": "The gate stays shut."}]
        revised = await propose_history_rewrite(llm, "test/model", history, "Open the gate")
        self.assertEqual(revised, [{"role": "assistant", "content": "The gate opens."}])
        self.assertEqual(history[0]["content"], "The gate stays shut.")
        self.assertEqual(create.await_args.kwargs["model"], "test/model")

    async def test_automatic_capture_queues_only_valid_generated_items(self):
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=(
                '{"items":[{"kind":"npcs","name":"Mira","content":"A traveling smith."}]}'
            )),
            finish_reason="stop",
        )])
        create = AsyncMock(return_value=response)
        llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_campaign(Path(directory) / "Campaign")
            saved = await capture_generated(llm, "test/model", "Mira the smith arrives.", paths.dynamic)
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["status"], "unreviewed")
            self.assertEqual(saved[0]["source"], "model")
            self.assertEqual(await capture_generated(llm, "test/model", "Mira returns.", paths.dynamic), [])
            self.assertEqual(len(list_entries(paths.dynamic, "npcs")), 1)
            response.choices[0].message.content = (
                '{"items":[{"kind":"npcs","name":"Borin","content":"A ranger."},'
                '{"kind":"npcs","name":"bad\\nname","content":"Invalid."}]}'
            )
            with self.assertRaises(OpenAIError):
                await capture_generated(llm, "test/model", "A story.", paths.dynamic)
            self.assertEqual(len(list_entries(paths.dynamic, "npcs")), 1)


if __name__ == "__main__":
    unittest.main()
