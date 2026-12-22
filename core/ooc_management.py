"""Shared validation for proposed out-of-character actions."""

import copy
import re

from openai import OpenAIError

from core.gamestate import ABILITIES, GameStateManager
from core.character_management import set_creation_character_field, update_character_inventory


COMMAND_PATTERNS = (
    r"notes (?:set .+|clear)",
    r"instructions (?:add .+|clear)",
    r"events (?:overwrite .+|remove [0-9]+|clear)",
    r"state (?:creation|advance)",
    r"creation end",
    r"history (?:save|clear|rewrite (?!(?:confirm|cancel)\s*$).+)",
    r"scene (?:create|describe|rename|enter|leave|activate|deactivate|delete) .+",
    r"entity (?:create|set|delete) .+",
    r"party (?:add|remove) .+",
)
NUMBER_FIELDS = {*ABILITIES, "health", "mana", "gold", "award_xp"}
ITEM_FIELDS = {"inventory_add", "inventory_drop"}
TEXT_FIELDS = {"description", "personality", "background", "race", "alignment"}


def has_conflicting_actions(actions: list[dict]) -> bool:
    if len(actions) <= 1:
        return False
    commands = [
        action["command"].casefold() for action in actions
        if action["kind"] == "command" and isinstance(action["command"], str)
    ]
    return any(command.startswith(("!dm events overwrite ", "!dm history rewrite "))
               or command == "!dm history clear" for command in commands)


def validate_action(action: object) -> dict[str, object] | None:
    if action is None:
        return None
    if not isinstance(action, dict):
        raise OpenAIError("Invalid OOC action.")
    if action.get("kind") == "command" and set(action) == {"kind", "command"}:
        command = action["command"]
        if not isinstance(command, str):
            raise OpenAIError("Unsupported OOC command.")
        command = command.strip()
        if (
            any(c in command for c in "\r\n")
            or len(command) > 1800 or not command.startswith("!dm ")
            or not any(re.fullmatch(pattern, command[4:], re.IGNORECASE) for pattern in COMMAND_PATTERNS)
        ):
            raise OpenAIError("Unsupported OOC command.")
        return {"kind": "command", "command": command}
    if action.get("kind") == "character" and set(action) == {"kind", "target", "field", "value"}:
        target, field, value = action["target"], action["field"], action["value"]
        if not isinstance(target, str) or not target.strip() or len(target) > 100:
            raise OpenAIError("Invalid character target.")
        if not isinstance(field, str) or field not in NUMBER_FIELDS | ITEM_FIELDS | TEXT_FIELDS:
            raise OpenAIError("Unsupported character field.")
        if field in TEXT_FIELDS:
            if not isinstance(value, str) or not value.strip():
                raise OpenAIError("Invalid character text.")
            value = " ".join(value.split())
        elif field in NUMBER_FIELDS:
            if type(value) is not int or value < 0 or (field == "award_xp" and value == 0):
                raise OpenAIError("Invalid character value.")
        elif (
            not isinstance(value, str) or not value.strip() or len(value.strip()) > 100
            or any(c in value for c in "\r\n")
        ):
            raise OpenAIError("Invalid inventory item.")
        return {"kind": "character", "target": target.strip(), "field": field, "value": value}
    raise OpenAIError("Invalid OOC action format.")


def resolve_player(state: GameStateManager, target: str) -> int:
    mention = re.fullmatch(r"<@!?([0-9]{1,20})>", target)
    if mention:
        user_id = int(mention.group(1))
        if user_id in state.players:
            return user_id
    else:
        matches = [user_id for user_id, player in state.players.items()
                   if player.name.casefold() == target.casefold()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Multiple characters have that name; use a Discord user mention.")
    raise ValueError("No character matches that name or user mention.")


def apply_character_action(state: GameStateManager, action: dict[str, object]) -> tuple[GameStateManager, int]:
    target, field, value = action["target"], action["field"], action["value"]
    if not isinstance(target, str) or not isinstance(field, str):
        raise ValueError("Invalid character action.")
    user_id = resolve_player(state, target)
    updated = copy.deepcopy(state)
    player = updated.players[user_id]
    if field in NUMBER_FIELDS:
        if type(value) is not int:
            raise ValueError("Invalid character value.")
        if field == "award_xp":
            player.award_experience(value)
        else:
            setattr(player, field, value)
    elif field in TEXT_FIELDS:
        if not isinstance(value, str):
            raise ValueError("Invalid character text.")
        set_creation_character_field(player, field, " ".join(value.split()))
    elif field in ITEM_FIELDS:
        if not isinstance(value, str):
            raise ValueError("Invalid inventory item.")
        update_character_inventory(player, field.removeprefix("inventory_"), value.strip())
    else:
        raise ValueError("Unsupported character field.")
    player.validate()
    return updated, user_id


