"""Isolated desktop session storage and read-only campaign access."""

import copy
import json
import os
import re
import tempfile
from pathlib import Path

from core.base_canon import _read_canon_file
from core.campaign_data import campaign_paths, prepare_campaign
from core.character_management import create_character_from_data
from core.gamestate import GameStateManager


def chat_from_history(history: list[dict[str, str]]) -> list[dict]:
    return [
        {"role": turn["role"], "content": turn["content"], "visibility": "player", "recallable": False}
        for turn in history
    ]


class DesktopStorage:
    @staticmethod
    def validate_name(name: str) -> str:
        name = name.strip()
        if (
            not name or len(name) > 80 or name in {".", ".."}
            or name.endswith(".") or any(char in name for char in '<>:"/\\|?*\r\n')
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", name)
        ):
            raise ValueError("Choose a valid campaign folder name of at most 80 characters.")
        return name

    @classmethod
    def create(cls, parent: Path, name: str) -> "DesktopStorage":
        name = cls.validate_name(name)
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError("Campaign parent must be an existing directory, not a symbolic link.")
        campaign = parent / name
        campaign.mkdir()
        try:
            prepare_campaign(campaign)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Campaign creation failed; a partial folder may remain at {campaign}: {exc}") from exc
        return cls(campaign)

    def __init__(self, campaign: Path):
        if campaign.is_symlink() or not campaign.is_dir():
            raise ValueError("Select an existing campaign directory, not a symbolic link.")
        self.campaign = campaign
        self.paths = campaign_paths(campaign)
        if self.paths.base_canon.is_symlink() or not self.paths.base_canon.is_dir():
            raise ValueError("Campaign BaseCanon directory is missing or is a symbolic link.")
        if self.paths.dynamic.is_symlink() or not self.paths.dynamic.is_dir():
            raise ValueError("Campaign DynamicContent directory is missing or is a symbolic link.")
        self.directory = self.paths.dynamic / "desktop"
        self.session = self.directory / "session.json"

    def _discord_data(self, path: Path) -> dict:
        legacy = self.paths.dynamic / path.name
        selected = path if path.exists() or path.is_symlink() else legacy
        for component in (self.paths.dynamic, selected.parent, selected):
            if component.is_symlink():
                raise ValueError(f"Campaign data must not be a symbolic link: {component}")
        if not selected.exists():
            return {}
        data = json.loads(selected.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not all(
            isinstance(key, str) and key.isdecimal() and int(key) > 0 for key in data
        ):
            raise ValueError(f"Invalid channel data in {selected}")
        return data

    def discord_channels(self) -> list[str]:
        paths = (self.paths.game_state, self.paths.history, self.paths.saves,
                 self.paths.notes, self.paths.runtime)
        channels = set()
        for path in paths:
            channels.update(self._discord_data(path))
        return sorted(channels, key=int)

    def load_discord(self, channel: str) -> tuple[GameStateManager, list[dict[str, str]], list[str]]:
        states = self._discord_data(self.paths.game_state)
        histories = self._discord_data(self.paths.history)
        if channel not in self.discord_channels():
            raise ValueError("The selected saved channel no longer exists.")
        warnings = []
        if channel in states:
            values = copy.deepcopy(states[channel])
            if not isinstance(values, dict) or not isinstance(values.get("players"), list):
                raise ValueError("Invalid saved channel state.")
            missing_ac = 0
            for player in values["players"]:
                if isinstance(player, dict) and "armour_class" not in player:
                    player["armour_class"] = 10
                    missing_ac += 1
            if missing_ac:
                warnings.append(
                    f"{missing_ac} older character sheet(s) had no armour class; "
                    "the default AC 10 was used. Review their stats."
                )
            state = GameStateManager.from_dict(values)
        else:
            state = GameStateManager()
            warnings.append("This channel has no saved character or scene state.")
        if state.pending_checks:
            warnings.append("This save has pending checks. Roll the required ability, then enter continue to resolve each action.")
        if channel not in histories:
            warnings.append("This channel has no saved conversation history.")
        turns = histories.get(channel, [])
        if not isinstance(turns, list) or not all(
            isinstance(turn, dict) and turn.get("role") in ("user", "assistant")
            and isinstance(turn.get("content"), str) for turn in turns
        ):
            raise ValueError("Invalid saved channel history.")
        history = [{"role": turn["role"], "content": turn["content"]} for turn in turns]
        return state, history, warnings

    def load_discord_session(self, channel: str):
        state, history, warnings = self.load_discord(channel)
        notes = self._discord_data(self.paths.notes).get(channel, "")
        if not isinstance(notes, str):
            raise ValueError("Invalid saved channel notes.")
        record = self._discord_data(self.paths.saves).get(channel, {"counter": 0, "saves": {}})
        if not isinstance(record, dict) or not isinstance(record.get("saves"), dict):
            raise ValueError("Invalid saved channel history snapshots.")
        saves = record["saves"]
        if not all(isinstance(key, str) and key.isdecimal() and int(key) > 0 for key in saves):
            raise ValueError("Invalid saved channel history snapshot numbers.")

        def turns_from(value):
            if not isinstance(value, list) or not all(
                isinstance(turn, dict) and turn.get("role") in ("user", "assistant")
                and isinstance(turn.get("content"), str) for turn in value
            ):
                raise ValueError("Invalid saved channel history.")
            return [{"role": turn["role"], "content": turn["content"]} for turn in value]

        numbers = sorted(saves, key=int)
        snapshots = []
        for number in numbers:
            if not isinstance(saves[number], dict):
                raise ValueError("Invalid saved channel history snapshot.")
            snapshots.append(turns_from(saves[number].get("history")))
        if [int(number) for number in numbers] != list(range(1, len(numbers) + 1)):
            warnings.append("Imported history saves were renumbered consecutively.")
        runtime = self._discord_data(self.paths.runtime).get(channel)
        if runtime is not None:
            if not isinstance(runtime, dict):
                raise ValueError("Invalid saved channel runtime.")
            if "transcript" in runtime:
                history = turns_from(runtime["transcript"])
        return state, history, warnings, {"notes": notes, "history_saves": snapshots}

    def character_sheets(self) -> list[Path]:
        directory = self.paths.base_canon / "characters" / "pcs"
        for path in (directory.parent, directory):
            if path.is_symlink():
                raise ValueError("Character sheet directories must not be symbolic links.")
        return sorted(directory.glob("*.json"), key=lambda path: path.name.casefold()) if directory.is_dir() else []

    def load_character_sheets(self) -> GameStateManager:
        sheets = self.character_sheets()
        if not sheets:
            raise ValueError("No JSON character sheets were found in BaseCanon/characters/pcs.")
        state = GameStateManager()
        for user_id, path in enumerate(sheets, 1):
            self.load_character_sheet(state, user_id, path)
        return state

    def load_character_sheet(self, state: GameStateManager, user_id: int, path: Path) -> None:
        if path not in self.character_sheets():
            raise ValueError("Choose a JSON character sheet from BaseCanon/characters/pcs.")
        try:
            data = json.loads(_read_canon_file(self.paths.base_canon, path))
            updated = copy.deepcopy(state)
            player = create_character_from_data(updated, user_id, data, freeform_import=True)
            state.players[user_id] = player
            state.character_exemptions.discard(user_id)
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise ValueError(f"Cannot import character sheet {path.name}: {exc}") from exc

    def load(self) -> tuple[GameStateManager, list[dict[str, str]], bool, list[dict], dict]:
        if self.directory.is_symlink() or self.session.is_symlink():
            raise ValueError("Desktop session must not be a symbolic link.")
        if not self.session.exists():
            return GameStateManager(), [], False, [], {"notes": "", "history_saves": []}
        data = json.loads(self.session.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data["version"] not in (1, 2, 3, 4)
            or set(data) != (
                {"version", "state", "history"}
                | ({"public_image"} if data["version"] >= 2 else set())
                | ({"chat_history"} if data["version"] >= 3 else set())
                | ({"notes", "history_saves"} if data["version"] >= 4 else set())
            )
            or (data["version"] >= 2 and type(data["public_image"]) is not bool)
        ):
            raise ValueError("Invalid desktop session.")
        history = data["history"]
        if not isinstance(history, list) or not all(
            isinstance(turn, dict) and set(turn) == {"role", "content"}
            and turn["role"] in ("user", "assistant", "event")
            and isinstance(turn["content"], str)
            for turn in history
        ):
            raise ValueError("Invalid desktop history.")
        chat_history = data["chat_history"] if data["version"] >= 3 else chat_from_history(history)
        if not isinstance(chat_history, list) or not all(
            isinstance(entry, dict)
            and set(entry) == {"role", "content", "visibility", "recallable"}
            and entry["role"] in ("user", "assistant", "event", "notice", "partial")
            and isinstance(entry["content"], str)
            and entry["visibility"] in ("player", "dm")
            and type(entry["recallable"]) is bool
            and (entry["role"] == "user" or not entry["recallable"])
            for entry in chat_history
        ):
            raise ValueError("Invalid desktop chat history.")
        notes = data.get("notes", "")
        saves = data.get("history_saves", [])
        if not isinstance(notes, str) or not isinstance(saves, list) or not all(
            isinstance(saved, list) and all(
                isinstance(turn, dict) and set(turn) == {"role", "content"}
                and turn["role"] in ("user", "assistant", "event") and isinstance(turn["content"], str)
                for turn in saved
            ) for saved in saves
        ):
            raise ValueError("Invalid desktop notes or saved histories.")
        return GameStateManager.from_dict(data["state"]), history, data.get("public_image", False), chat_history, {
            "notes": notes, "history_saves": saves,
        }

    def save(
        self, state: GameStateManager, history: list[dict[str, str]], public_image: bool, chat_history: list[dict],
        metadata: dict,
    ) -> None:
        if self.directory.is_symlink() or self.session.is_symlink():
            raise ValueError("Desktop session must not be a symbolic link.")
        self.directory.mkdir(exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(
                    {"version": 4, "state": state.to_dict(), "history": history,
                     "public_image": public_image, "chat_history": chat_history, **metadata},
                    stream, ensure_ascii=False, indent=2,
                )
            os.replace(temporary, self.session)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
