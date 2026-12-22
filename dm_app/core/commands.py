"""Desktop command handling, independent of Discord and Qt."""

import copy
import os
import random
import re
from pathlib import Path

from core.base_canon import _read_canon_file
from core.campaign_tracking import describe_tracking_command
from core.character_management import (
    character_skill_choices, character_summary, learn_character_ability,
    set_creation_character_field, update_character_inventory,
)
from core.gamestate import ABILITIES, GameState, GameStateManager, RollFrequency
from core.message_utils import format_inventory
from core.ooc_management import apply_character_action


PLAYER_HELP = (
    "Commands: !character create Name | Class | STR DEX CON INT WIS CHA | Description | Race | "
    "Background [| Personality]; !character list, sheet, stats, edit, delete confirm, description, "
    "personality, image PATH or clear, inventory [show|add|drop], skills, learn, roll; !roll ABILITY. "
    "For an imported pending check, roll and then enter continue."
)
DM_HELP = (
    "\nDM: !dm character help|list|show|create|import|set|delete|image|skip|require; "
    "!dm xp; !dm scene, entity, party; "
    "!dm state [creation|advance]; !dm creation end; !dm model [acting|planning|conversation]; "
    "!dm rolls [all|standard|limited]; !dm tracking [on|off]; !dm notes [set|clear]; "
    "!dm instructions [show|add|clear]; !dm history [save|saves|show|load|clear|rewrite]; "
    "!dm direct, ooc, instruct, events, generated, delta, campaign, act, image. "
    "Character targets are names, numeric IDs, or Discord mentions."
)


def _selected(engine):
    player = engine.state.players.get(engine.player_id)
    if player is None:
        raise ValueError("Select or create a character first.")
    return player


def _target(state, text):
    text = text.strip()
    mention = re.fullmatch(r"<@!?([0-9]+)>", text)
    if mention or text.isdecimal():
        player = state.players.get(int(mention.group(1) if mention else text))
        if player is None:
            raise ValueError("No character has that ID.")
        return player
    matches = [player for player in state.players.values() if player.name.casefold() == text.casefold()]
    if len(matches) != 1:
        raise ValueError("Character name is unknown or ambiguous; use an ID.")
    return matches[0]


def _character(engine, text):
    parts = text.split(maxsplit=2)
    action = parts[1].casefold() if len(parts) > 1 else "help"
    argument = parts[2].strip() if len(parts) > 2 else ""
    if action == "help":
        return PLAYER_HELP
    if action == "create":
        fields = [part.strip() for part in argument.split("|")]
        if len(fields) not in (6, 7):
            raise ValueError("Use !character create Name | Class | STR DEX CON INT WIS CHA | Description | Race | Background [| Personality].")
        try:
            scores = [int(value) for value in fields[2].split()]
        except ValueError as exc:
            raise ValueError("Ability scores must be integers.") from exc
        player_id = max(engine.state.players, default=0) + 1
        player = engine.state.create_player(
            player_id, fields[0], fields[1], scores, description=fields[3],
            race=fields[4], background=fields[5], personality=fields[6] if len(fields) == 7 else "",
        )
        engine.player_id = player_id
        engine.dirty = True
        return f"Created {player.name}."
    if action == "list" and not argument:
        return "\n".join(f"{p.name} (ID {p.user_id})" for p in engine.state.players.values()) or "No characters have been created."
    player = _selected(engine)
    if action in ("sheet", "stats") and not argument:
        return character_summary(player)
    if action == "edit" and not argument:
        return ("Use !character description, personality, inventory, learn, or image to edit your character. "
                "A DM can change other fields with !dm character set.")
    if action == "delete":
        if argument.casefold() != "confirm":
            return "Deleting a character is permanent. Use !character delete confirm."
        updated = copy.deepcopy(engine.state)
        updated.delete_player(player.user_id)
        engine.state = updated
        engine.player_id = next(iter(updated.players), None)
        engine.dirty = True
        return "Character deleted."
    if action == "roll":
        return _roll(engine, argument)
    if action == "image":
        if argument.casefold() == "clear":
            player.image = ""
            engine.dirty = True
            return "Character image cleared."
        if not argument:
            raise ValueError("Use !character image <path> or !character image clear.")
        engine.set_portrait(Path(argument))
        return "Character image updated."
    updated = copy.deepcopy(engine.state)
    player = updated.players[player.user_id]
    if action in ("description", "personality"):
        if not argument:
            raise ValueError(f"Use !character {action} <text>.")
        setattr(player, action, argument)
        player.validate()
        result = f"Character {action} updated."
    elif action == "inventory":
        args = argument.split(maxsplit=1)
        if not args or (len(args) == 1 and args[0].casefold() == "show"):
            return f"Your inventory: {format_inventory(player.inventory)}" if player.inventory else "Your inventory is empty."
        if len(args) != 2 or args[0].casefold() not in ("add", "drop"):
            raise ValueError("Use !character inventory [show|add <item>|drop <item>].")
        operation, item = args[0].casefold(), args[1].strip()
        changed = update_character_inventory(player, operation, item)
        result = f"{'Added' if operation == 'add' else 'Dropped'} {changed}."
    elif action == "skills" and not argument:
        return character_skill_choices(player)
    elif action == "learn":
        choice = learn_character_ability(player, argument)
        player.validate()
        result = f"Learned {choice}."
    else:
        raise ValueError("Unknown character command. Use !character help.")
    engine.state = updated
    engine.dirty = True
    return result


def _roll(engine, ability):
    player = _selected(engine)
    ability = ability.strip().casefold()
    if ability not in ABILITIES:
        raise ValueError("Choose " + ", ".join(ABILITIES) + ".")
    pending = engine.state.pending_checks.get(player.user_id)
    if pending and pending.ability != ability:
        raise ValueError(f"Your pending action requires !character roll {pending.ability}.")
    if pending and pending.result is not None:
        return f"Using your saved roll: {pending.result} Enter continue to resolve the action."
    die = random.SystemRandom().randint(1, 20)
    result = f"{player.name} rolled {ability}: {die} {player.modifier(ability):+d} = {die + player.modifier(ability)}."
    if pending:
        pending.result = result
    engine.history.append({"role": "event", "content": result})
    engine.dirty = True
    return result + (" Enter continue to resolve the action." if pending else "")


def _dm_character(engine, argument):
    parts = argument.split(maxsplit=1)
    action = parts[0].casefold() if parts else "help"
    rest = parts[1].strip() if len(parts) == 2 else ""
    if action == "help":
        return ("Use !dm character list, show <name or ID>, create <ID> | Name | Class | scores | "
                "Description | Race | Background [| Personality], set <name or ID> | <field> | <value>, "
                "import <name or ID> | <filename.json> [| confirm], delete <name or ID> confirm, "
                "image <name or ID> | <path or clear>, or skip/require [player ID].")
    if action in ("skip", "require"):
        from core.character_management import set_character_exemption
        mention = re.fullmatch(r"<@!?([0-9]+)>", rest)
        target = mention.group(1) if mention else rest
        if target and not target.isdecimal():
            raise ValueError("Use a positive player ID or omit it for the local player.")
        user_id = int(target) if target else engine.player_id or 1
        set_character_exemption(engine.state, user_id, action == "skip")
        engine.dirty = True
        return f"Player {user_id} is {'exempt from' if action == 'skip' else 'required to complete'} character creation."
    if action == "list" and not rest:
        return "\n".join(f"{p.name} (ID {p.user_id}, {p.character_class})" for p in engine.state.players.values()) or "No characters have been created."
    if action == "show":
        return character_summary(_target(engine.state, rest))
    if action == "image":
        fields = [part.strip() for part in rest.split("|", 1)]
        if len(fields) != 2 or not all(fields):
            raise ValueError("Use !dm character image <name or ID> | <path or clear>.")
        player = _target(engine.state, fields[0])
        if fields[1].casefold() == "clear":
            player.image = ""
            engine.dirty = True
        else:
            engine.set_portrait(Path(fields[1]), player_id=player.user_id)
        return f"Character image {'cleared' if fields[1].casefold() == 'clear' else 'updated'} for {player.name}."
    if action == "import":
        if engine.state.current_state != GameState.CHARACTER_CREATION:
            raise ValueError("Importing characters is only available during character creation.")
        fields = [part.strip() for part in rest.split("|")]
        if len(fields) not in (2, 3) or (len(fields) == 3 and fields[2].casefold() != "confirm"):
            raise ValueError("Use !dm character import <name or ID> | <filename.json> [| confirm].")
        mention = re.fullmatch(r"<@!?([0-9]+)>", fields[0])
        target = mention.group(1) if mention else fields[0]
        user_id = int(target) if target.isdecimal() else _target(engine.state, target).user_id
        if user_id <= 0 or user_id in engine.state.pending_checks:
            raise ValueError("Choose a positive ID without a pending check.")
        path = next((path for path in engine.storage.character_sheets() if path.name == fields[1]), None)
        if path is None:
            raise ValueError("Character sheet not found in BaseCanon/characters/pcs.")
        source = _read_canon_file(engine.storage.paths.base_canon, path)
        original = engine.state.to_dict()
        if len(fields) == 3:
            proposal = engine.character_import_proposal
            engine.character_import_proposal = None
            if proposal is None or proposal[:4] != (user_id, path.name, source, original):
                raise ValueError("Import preview missing or changed; request the replacement again.")
            updated = copy.deepcopy(engine.state)
            updated.delete_player(user_id)
            updated.players[user_id] = copy.deepcopy(proposal[4])
        else:
            engine.character_import_proposal = None
            updated = copy.deepcopy(engine.state)
            existing = updated.players.get(user_id)
            if existing is not None:
                updated.delete_player(user_id)
            engine.storage.load_character_sheet(updated, user_id, path)
            if existing is not None:
                engine.character_import_proposal = (
                    user_id, path.name, source, original, copy.deepcopy(updated.players[user_id]),
                )
                return (f"Replacing {existing.name} removes them from scenes and the party.\n"
                        f"Proposed replacement:\n{character_summary(updated.players[user_id])}\n"
                        f"Use !dm character import {user_id} | {path.name} | confirm.")
        engine.state = updated
        engine.dirty = True
        return f"Character imported: {updated.players[user_id].name} (ID {user_id})."
    if action == "create":
        if engine.state.current_state != GameState.CHARACTER_CREATION:
            raise ValueError("Creating characters is only available during character creation.")
        fields = [part.strip() for part in rest.split("|")]
        if len(fields) not in (7, 8):
            raise ValueError("Use !dm character create <ID> | Name | Class | scores | Description | Race | Background [| Personality].")
        mention = re.fullmatch(r"<@!?([0-9]+)>", fields[0])
        target = mention.group(1) if mention else fields[0]
        if not target.isdecimal() or int(target) <= 0:
            raise ValueError("Use a positive numeric character ID or mention.")
        try:
            scores = [int(value) for value in fields[3].split()]
        except ValueError as exc:
            raise ValueError("Ability scores must be integers.") from exc
        updated = copy.deepcopy(engine.state)
        player = updated.create_player(
            int(target), fields[1], fields[2], scores, description=fields[4], race=fields[5],
            background=fields[6], personality=fields[7] if len(fields) == 8 else "",
        )
        engine.state = updated
        engine.dirty = True
        return f"Created {player.name} (ID {player.user_id})."
    if action == "set":
        fields = [part.strip() for part in rest.split("|", 2)]
        if len(fields) != 3:
            raise ValueError("Use !dm character set <name or ID> | <field> | <value>.")
        target = _target(engine.state, fields[0])
        if target.user_id in engine.state.pending_checks:
            raise ValueError("Resolve that character's pending check before editing.")
        updated = copy.deepcopy(engine.state)
        set_creation_character_field(updated.players[target.user_id], fields[1].casefold(), fields[2])
        engine.state = updated
        engine.dirty = True
        return f"Updated {target.name}'s {fields[1]}."
    if action == "delete":
        if engine.state.current_state != GameState.CHARACTER_CREATION:
            raise ValueError("Deleting characters is only available during character creation.")
        if not rest.casefold().endswith(" confirm"):
            raise ValueError("Use !dm character delete <name or ID> confirm.")
        target = _target(engine.state, rest[:-8].strip())
        updated = copy.deepcopy(engine.state)
        updated.delete_player(target.user_id)
        engine.state = updated
        if engine.player_id == target.user_id:
            engine.player_id = next(iter(updated.players), None)
        engine.dirty = True
        return "Character deleted."
    raise ValueError("Use !dm character help.")


def _tracking(engine, category, argument, full_text):
    parts = argument.split(maxsplit=1)
    action = parts[0].casefold() if parts else "list"
    target = parts[1].strip() if len(parts) == 2 else ""
    result = describe_tracking_command(engine.state, category, action, target)
    return result if result is not None else engine._tracking_command(full_text)


def ooc_snapshot(engine):
    return {
        "state": engine.state.to_dict(), "history": copy.deepcopy(engine.history),
        "saves": copy.deepcopy(engine.history_saves), "notes": engine.notes, "public_image": engine.public_image,
    }


def _ooc(engine, argument):
    lower = argument.casefold()
    if lower == "show":
        return "\n".join(f"{i}. {item}" for i, item in enumerate(engine.state.ooc_comments, 1)) or "No OOC comments saved."
    if lower in ("clear", "clear confirm"):
        if lower == "clear":
            return "Use !dm ooc clear confirm to permanently clear OOC comments."
        engine.state.ooc_comments.clear()
        engine.ooc_proposal = None
        engine.dirty = True
        return "OOC comments cleared."
    if lower == "images":
        return "\n".join(f"{i}. {item['description']}" for i, item in enumerate(engine.state.images, 1)) or "No campaign images saved."
    if lower == "cancel":
        if engine.ooc_proposal is None:
            raise ValueError("No OOC change is awaiting confirmation.")
        engine.ooc_proposal = None
        return "OOC change cancelled."
    if lower == "confirm":
        proposal = engine.ooc_proposal
        if proposal is None:
            raise ValueError("No OOC change is awaiting confirmation.")
        engine.ooc_proposal = None
        if ooc_snapshot(engine) != proposal["snapshot"]:
            raise ValueError("Campaign data changed since the preview; request the change again.")
        candidate = copy.deepcopy(engine)
        if proposal["comment"] is not None:
            candidate.state.ooc_comments.append(proposal["comment"])
        for action in proposal["actions"]:
            if action["kind"] == "character":
                candidate.state, _ = apply_character_action(candidate.state, action)
            elif action["kind"] == "command":
                prepared = proposal.get("prepared")
                if prepared is not None:
                    if "state" in prepared:
                        candidate.state = copy.deepcopy(prepared["state"])
                    candidate.history = copy.deepcopy(prepared["history"])
                else:
                    candidate.command(action["command"])
            elif action["kind"] == "images_remove":
                for index in sorted(action["indexes"], reverse=True):
                    del candidate.state.images[index]
                if not candidate.state.images:
                    candidate.public_image = False
            else:
                raise ValueError("Invalid OOC action.")
        engine.state, engine.history, engine.notes = candidate.state, candidate.history, candidate.notes
        engine.history_saves, engine.public_image = candidate.history_saves, candidate.public_image
        engine.player_id = candidate.player_id
        engine.dirty = True
        return "OOC instruction and proposed changes applied. Save the session to persist them."
    if lower == "images clear" or lower.startswith("images remove "):
        if engine.ooc_proposal is not None:
            raise ValueError("Confirm or cancel the pending OOC change first.")
        if lower == "images clear":
            indexes = list(range(len(engine.state.images)))
        else:
            number = lower.removeprefix("images remove ").strip()
            indexes = [int(number) - 1] if number.isdecimal() else []
        if not indexes or any(index < 0 or index >= len(engine.state.images) for index in indexes):
            raise ValueError("No matching campaign images. Use !dm ooc images to list them.")
        engine.ooc_proposal = {
            "snapshot": ooc_snapshot(engine), "comment": None,
            "actions": [{"kind": "images_remove", "indexes": indexes}],
        }
        return f"Proposed removal of {len(indexes)} campaign image(s). Use !dm ooc confirm or cancel."
    raise ValueError("Use !dm ooc <comment>, show, confirm, cancel, clear, or images.")


def _dm(engine, text):
    parts = text.split(maxsplit=2)
    category = parts[1].casefold() if len(parts) > 1 else "help"
    argument = parts[2].strip() if len(parts) > 2 else ""
    if category == "help":
        return PLAYER_HELP + DM_HELP
    if category == "character":
        return _dm_character(engine, argument)
    if category == "ooc":
        return _ooc(engine, argument)
    if category in ("generated", "delta"):
        from dm_app.core.review import execute_review
        return execute_review(engine, category, argument)
    if category == "campaign":
        action, _, name = argument.partition(" ")
        action, name = action.casefold(), name.strip()
        if action == "list" and not name:
            parent = engine.storage.campaign.parent
            names = sorted((
                path.name for path in parent.iterdir()
                if not path.is_symlink() and path.is_dir()
                and (path / "BaseCanon").is_dir() and (path / "DynamicContent").is_dir()
            ), key=str.casefold)
            return "\n".join(f"{item}{' (active)' if item == engine.storage.campaign.name else ''}"
                             for item in names) or "No campaigns have been created."
        if action in ("create", "save", "load") and name:
            from dm_app.core.storage import DesktopStorage
            name = DesktopStorage.validate_name(name)
            if action == "load" and engine.state.pending_checks:
                raise ValueError("Resolve all pending checks before loading a campaign.")
            engine.campaign_request = (action, name)
            return f"Preparing to {action} campaign {name}."
        raise ValueError("Use !dm campaign create, save, or load <name>, or !dm campaign list.")
    if category in ("scene", "entity", "party"):
        return _tracking(engine, category, argument, text)
    if category == "rolls":
        if not argument:
            return f"Roll frequency: {engine.state.roll_frequency.value}."
        try:
            frequency = RollFrequency(argument.casefold())
        except ValueError as exc:
            raise ValueError("Choose !dm rolls all, standard, or limited.") from exc
        engine.state.roll_frequency = frequency
        engine.dirty = True
        return f"Roll frequency changed to {frequency.value}. Existing pending checks remain."
    if category == "tracking":
        if not argument:
            return f"Tracking is {'on' if engine.state.tracking_enabled else 'off'}."
        if argument.casefold() not in ("on", "off"):
            raise ValueError("Use !dm tracking on or !dm tracking off.")
        engine.state.tracking_enabled = argument.casefold() == "on"
        engine.dirty = True
        return f"Tracking is now {argument.casefold()}."
    if category == "model":
        if not argument:
            return f"Current model: {engine.model}."
        mode = argument.casefold()
        keys = {
            "acting": "OPENROUTER_MODEL", "planning": "OPENROUTER_PLANNING_MODEL",
            "conversation": "OPENROUTER_CONVERSATION_MODEL",
        }
        if mode not in keys:
            raise ValueError("Choose !dm model acting, planning, or conversation.")
        model = os.getenv(keys[mode], "").strip()
        if not model:
            raise ValueError(f"Set {keys[mode]} before using {mode} mode.")
        engine.model = model
        return f"Model changed to {model} ({mode})."
    if category == "xp":
        target, separator, amount = argument.rpartition(" ")
        if not separator or not amount.isdecimal() or int(amount) <= 0:
            raise ValueError("Use !dm xp <character name or ID> <positive amount>.")
        player = _target(engine.state, target)
        updated = copy.deepcopy(engine.state)
        changed = updated.players[player.user_id]
        old_level = changed.level
        changed.award_experience(int(amount))
        changed.validate()
        engine.state = updated
        engine.dirty = True
        return f"{changed.name}: {changed.experience} XP, level {changed.level}; levels gained: {changed.level - old_level}."
    if category == "state" and not argument:
        return f"Campaign state: {engine.state.current_state.name.replace('_', ' ').title()}."
    if (category, argument.casefold()) in (("state", "creation"), ("state", "advance"), ("creation", "end")):
        updated = copy.deepcopy(engine.state)
        if argument.casefold() == "creation":
            updated.start_character_creation()
        elif argument.casefold() == "advance":
            updated.advance_state()
        else:
            updated.end_character_creation()
        engine.state = updated
        engine.dirty = True
        return f"Campaign state: {updated.current_state.name.replace('_', ' ').title()}."
    if category == "notes":
        action, _, value = argument.partition(" ")
        if not action or action.casefold() == "show":
            return engine.notes or "No campaign notes saved."
        if action.casefold() == "set" and value.strip():
            engine.notes = value.strip()
        elif action.casefold() == "clear" and not value.strip():
            engine.notes = ""
        else:
            raise ValueError("Use !dm notes [set <text>|clear].")
        engine.dirty = True
        return "Campaign notes updated."
    if category == "instructions":
        action, _, value = argument.partition(" ")
        if action.casefold() == "show" and not value:
            return "\n".join(engine.state.instructions) or "No campaign instructions saved."
        if action.casefold() == "add" and value.strip():
            engine.state.instructions.append(value.strip())
        elif action.casefold() == "clear" and not value.strip():
            engine.state.instructions.clear()
        else:
            raise ValueError("Use !dm instructions show, add <text>, or clear.")
        engine.dirty = True
        return "Campaign instructions updated."
    if category == "events":
        action, _, value = argument.partition(" ")
        if action.casefold() == "list" and not value:
            return "\n".join(
                f"{index}. {'[bypass rules] ' if item.bypass_rules else ''}{item.instructions}"
                for index, item in enumerate(engine.state.event_overrides, 1)
            ) or "No event overrides saved."
        if engine.state.pending_checks:
            raise ValueError("Resolve all pending checks before changing event overrides.")
        if action.casefold() == "clear" and not value:
            engine.state.event_overrides.clear()
        elif action.casefold() == "remove" and value.isdecimal():
            index = int(value)
            if not 1 <= index <= len(engine.state.event_overrides):
                raise ValueError("That event override number does not exist.")
            engine.state.event_overrides.pop(index - 1)
        else:
            raise ValueError("Use !dm events show, list, overwrite <text>, remove <number>, or clear.")
        engine.dirty = True
        return "Event overrides updated."
    if category == "history":
        action, _, value = argument.partition(" ")
        if action.casefold() == "rewrite":
            operation = value.strip().casefold()
            if operation == "cancel":
                if engine.history_rewrite_proposal is None:
                    raise ValueError("No history rewrite is awaiting confirmation.")
                engine.history_rewrite_proposal = None
                return "History rewrite cancelled."
            if operation == "confirm":
                if engine.state.pending_checks:
                    raise ValueError("Resolve all pending checks before rewriting history.")
                proposal = engine.history_rewrite_proposal
                engine.history_rewrite_proposal = None
                if proposal is None:
                    raise ValueError("No history rewrite is awaiting confirmation.")
                if engine.history != proposal["original"] or engine.history_saves != proposal["saves"]:
                    raise ValueError("History changed since the preview; request a new rewrite.")
                engine.history = copy.deepcopy(proposal["revised"])
                engine.dirty = True
                return "History rewritten. Visible chat is unchanged; save the session to persist the rewrite."
            raise ValueError("Use !dm history rewrite <instructions>, confirm, or cancel.")
        if action.casefold() == "save" and not value:
            engine.history_saves.append(copy.deepcopy(engine.history))
            engine.dirty = True
            return f"History save #{len(engine.history_saves)} created. Save the desktop session to persist it."
        if action.casefold() == "saves" and not value:
            return "\n".join(f"#{i}: {len(item)} turns" for i, item in enumerate(engine.history_saves, 1)) or "No history saves."
        if action.casefold() == "load" and value.isdecimal() and 1 <= int(value) <= len(engine.history_saves):
            if engine.state.pending_checks:
                raise ValueError("Resolve all pending checks before loading history.")
            engine.history = copy.deepcopy(engine.history_saves[int(value) - 1])
            engine.dirty = True
            return f"Loaded history save #{value}. Characters and visible chat are unchanged."
        if action.casefold() == "clear" and not value:
            engine.state = GameStateManager()
            engine.history.clear()
            engine.notes = ""
            engine.player_id = None
            engine.public_image = False
            engine.dirty = True
            return "Campaign state, notes, and model history cleared. Visible chat and history saves remain."
        raise ValueError("Use !dm history save, saves, load <number>, or clear.")
    raise ValueError("Unknown desktop DM command. Use !dm help.")


def execute_command(engine, text):
    text = text.strip()
    lower = text.casefold()
    if lower == "!help":
        return PLAYER_HELP + (DM_HELP if engine.is_dm else "")
    if lower == "!dm" or lower.startswith("!dm "):
        if not engine.is_dm:
            raise PermissionError("DM privileges are required.")
        return _dm(engine, text)
    if lower == "!character" or lower.startswith("!character "):
        return _character(engine, text)
    if lower.startswith("!roll "):
        return _roll(engine, text[6:])
    raise ValueError("Unknown desktop command. Use !help.")
