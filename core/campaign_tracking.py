"""Campaign tracking operations shared by frontends."""

import copy
import json
import re
from dataclasses import asdict

from core.character_management import character_summary, set_creation_character_field
from core.character_options import class_options
from core.gamestate import ABILITIES, Entity, GameStateManager, Scene, validate_tracking_name
from core.message_utils import format_inventory


def _parts(argument: str, count: int) -> list[str]:
    parts = [part.strip() for part in argument.split("|")]
    if len(parts) != count or any(not part for part in parts):
        raise ValueError(f"Provide {count} nonempty fields separated by `|`.")
    return parts


def _scene(state: GameStateManager, name: str) -> Scene:
    key = name.casefold().strip()
    scene = state.scenes.get(key)
    if scene is None:
        matches = [s for k, s in state.scenes.items() if key and (key in k or k in key)]
        if len(matches) == 1:
            scene = matches[0]
        elif len(state.active_scenes) == 1:
            scene = state.scenes[next(iter(state.active_scenes))]
    if scene is None:
        raise ValueError("No scene has that name.")
    return scene


def _entity(state: GameStateManager, name: str) -> Entity:
    entity = state.entities.get(name.casefold())
    if entity is None:
        raise ValueError("No entity has that name.")
    return entity


def _reference(state: GameStateManager, target: str) -> str:
    mention = re.fullmatch(r"<@!?([0-9]{1,20})>", target)
    if mention:
        user_id = int(mention.group(1))
        if user_id not in state.players:
            raise ValueError("That user has no character.")
        return f"player:{user_id}"
    return f"entity:{_entity(state, target).name.casefold()}"


def _player(state: GameStateManager, target: str):
    """Resolve a player character from a mention, exact name, or unique partial name."""
    target = target.strip()
    mention = re.match(r"<@!?([0-9]{1,20})>", target)
    if mention:
        player = state.players.get(int(mention.group(1)))
        if player is None:
            raise ValueError("That user has no character.")
        return player
    key = target.casefold()
    matches = [p for p in state.players.values() if p.name.casefold() == key]
    if not matches and key:
        matches = [p for p in state.players.values() if key in p.name.casefold()]
    if len(matches) != 1:
        raise ValueError("The gold target is unknown or ambiguous; use a player mention.")
    return matches[0]


def _number(value: str) -> int | None:
    if value == "?":
        return None
    if not value.isdecimal():
        raise ValueError("Use a nonnegative integer or '?' for an unknown stat.")
    return int(value)


CHARACTER_TOOLS = {
    "update_character_gold": "gold_change",
    "update_character_experience": "xp_change",
    "update_character_level": "level_change",
    "update_character_mana": "mana_change",
    "update_character_max_health": "max_health_change",
    "update_character_max_mana": "max_mana_change",
    "update_character_ability": "score_change",
    "update_character_inventory": "item",
    "update_character_skills": "skill",
}


PROFILE_FIELDS = ("description", "personality", "background", "race", "alignment")


def _apply_character_tool(state: GameStateManager, name: str, data: dict) -> str:
    key = CHARACTER_TOOLS[name]
    extra = {"update_character_ability": {"ability"}, "update_character_inventory": {"action"},
             "update_character_skills": {"action"}}.get(name, set())
    if set(data) != {"character", key} | extra or not isinstance(data["character"], str):
        raise ValueError(f"Invalid arguments for {name}.")
    player = _player(state, data["character"])
    snapshot = copy.deepcopy(player.__dict__)
    value = data[key]
    try:
        if name in {"update_character_inventory", "update_character_skills"}:
            if data["action"] not in {"add", "remove"} or not isinstance(value, str):
                raise ValueError(f"Invalid arguments for {name}.")
            value = value.strip()
            if not value or len(value) > 100 or "\n" in value or "\r" in value:
                raise ValueError("Names must be 1-100 characters on one line.")
            items = player.inventory if name == "update_character_inventory" else player.learned_abilities
            match = next((i for i, item in enumerate(items) if item.casefold() == value.casefold()), None)
            if data["action"] == "add":
                if name == "update_character_skills":
                    options = class_options(player.character_class)
                    if (
                        value not in options["skills"] + options["spells"]
                        or value in items or len(items) >= player.level
                    ):
                        raise ValueError("Invalid learned abilities.")
                items.append(value)
            elif match is None:
                raise ValueError(f"{player.name} does not have '{value}'.")
            else:
                items.pop(match)
            player.validate()
            return f"{player.name} {'inventory' if name.endswith('inventory') else 'skills and spells'}: " + (
                ", ".join(items) or "none"
            )
        if type(value) is not int or not -1000000 <= value <= 1000000:
            raise ValueError(f"Invalid arguments for {name}.")
        if name == "update_character_gold":
            player.gold = max(0, player.gold + value)
            result = f"gold is now {player.gold}"
        elif name == "update_character_experience":
            if value >= 0:
                if value:
                    player.award_experience(value)
            else:
                player.experience = max(0, player.experience + value)
            result = f"experience is now {player.experience} XP (level {player.level})"
        elif name == "update_character_level":
            player.level = max(1, player.level + value)
            result = f"level is now {player.level}"
        elif name == "update_character_mana":
            player.mana = max(0, min(player.max_mana, player.mana + value))
            result = f"mana is now {player.mana}/{player.max_mana}"
        elif name in {"update_character_max_health", "update_character_max_mana"}:
            stat = "health" if name.endswith("health") else "mana"
            old_max = getattr(player, f"max_{stat}")
            new_max = max(1 if stat == "health" else 0, old_max + value)
            setattr(player, f"max_{stat}_override", new_max)
            # Gaining maximum also grants the same amount of current points; losing it only clamps.
            current = getattr(player, stat) + max(0, new_max - old_max)
            setattr(player, stat, max(0, min(new_max, current)))
            result = f"{stat} is now {getattr(player, stat)}/{new_max}"
        else:
            ability = data["ability"]
            if ability not in ABILITIES:
                raise ValueError(f"Ability must be one of: {', '.join(ABILITIES)}.")
            setattr(player, ability, max(1, min(30, getattr(player, ability) + value)))
            player.health = min(player.health, player.max_health)
            player.mana = min(player.mana, player.max_mana)
            result = f"{ability} is now {getattr(player, ability)}"
        player.validate()
        return f"{player.name} {result}."
    except Exception:
        player.__dict__.clear()
        player.__dict__.update(snapshot)
        raise


def _apply_profile_tool(state: GameStateManager, data: dict) -> str:
    if set(data) != {"character", "field", "value"} or not all(isinstance(data[k], str) for k in data):
        raise ValueError("Invalid arguments for update_character_profile.")
    if data["field"] not in PROFILE_FIELDS:
        raise ValueError(f"Field must be one of: {', '.join(PROFILE_FIELDS)}.")
    player = _player(state, data["character"])
    snapshot = copy.deepcopy(player.__dict__)
    try:
        set_creation_character_field(player, data["field"], " ".join(data["value"].split()))
        player.validate()
    except Exception:
        player.__dict__.clear()
        player.__dict__.update(snapshot)
        raise
    return f"{player.name} {data['field']} updated."


def apply_model_tool(state: GameStateManager, name: str, arguments: str) -> str:
    try:
        data = json.loads(arguments)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid tool arguments.") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid tool arguments.")
    if name == "get_character_stats":
        if set(data) - {"entity_name"} or not isinstance(data.get("entity_name", ""), str):
            raise ValueError("Invalid stats lookup.")
        return verified_stats(state, data.get("entity_name", ""))
    if name == "update_campaign_tracking" and set(data) == {"command"}:
        return apply_tracking_change(state, data["command"], automatic=True)
    if name in CHARACTER_TOOLS:
        return _apply_character_tool(state, name, data)
    if name == "update_character_profile":
        return _apply_profile_tool(state, data)
    if name != "update_entity_health" or set(data) != {"entity_name", "hp_change"}:
        raise ValueError("Unsupported tracking tool or arguments.")
    target, change = data["entity_name"], data["hp_change"]
    if not isinstance(target, str) or type(change) is not int or not -1000000 <= change <= 1000000:
        raise ValueError("Invalid health update.")
    target = target.strip()
    if re.fullmatch(r"<@!?[0-9]{1,20}>", target):
        reference = _reference(state, target)
    else:
        players = [user_id for user_id, player in state.players.items() if player.name.casefold() == target.casefold()]
        entity = state.entities.get(target.casefold())
        if len(players) + int(entity is not None) == 0 and target:
            # Tolerate partial names such as "crone" for "Blighted Crone".
            key = target.casefold()
            players = [uid for uid, p in state.players.items() if key in p.name.casefold()]
            partial = [e for k, e in state.entities.items() if key in k]
            if len(players) + len(partial) == 1 and partial:
                entity, target = partial[0], partial[0].name
        if len(players) + int(entity is not None) != 1:
            raise ValueError("The health target is unknown or ambiguous; use a player mention.")
        reference = f"player:{players[0]}" if players else f"entity:{target.casefold()}"
    if not any(reference in state.scenes[key].entities for key in state.active_scenes):
        # Infer the scene: a known target being hurt or healed must be present in play.
        if not state.active_scenes:
            if state.scenes:
                state.active_scenes.add(next(reversed(state.scenes)))
            else:
                scene = Scene("Current Scene", "Scene inferred from ongoing play.")
                scene.validate()
                state.scenes["current scene"] = scene
                state.active_scenes.add("current scene")
        state.scenes[sorted(state.active_scenes)[0]].entities.append(reference)
    if reference.startswith("player:"):
        player = state.players[int(reference[len("player:"):])]
        player.health = max(0, min(player.max_health, player.health + change))
        player.validate()
        return f"{player.name} HP is now {player.health}/{player.max_health}."
    entity = state.entities[reference[len("entity:"):]]
    if entity.hp is None:
        raise ValueError("The entity's current HP is unknown.")
    entity.hp = max(0, entity.hp + change)
    if entity.max_hp is not None:
        entity.hp = min(entity.hp, entity.max_hp)
    entity.validate()
    return f"{entity.name} HP is now {entity.hp}/{entity.max_hp if entity.max_hp is not None else '?'}."


def apply_tracking_change(state: GameStateManager, command: str, *, automatic: bool = False) -> str:
    if not isinstance(command, str) or len(command) > 1800 or any(c in command for c in "\r\n"):
        raise ValueError("Invalid tracking command.")
    parts = command.split(maxsplit=3)
    if len(parts) != 4 or parts[0].lower() != "!dm":
        raise ValueError("Invalid tracking command.")
    category, operation, argument = parts[1].lower(), parts[2].lower(), parts[3].strip()
    if not argument:
        raise ValueError("A tracking command argument is required.")
    if automatic and operation == "delete":
        raise ValueError("Automatic tracking cannot delete records.")

    if category == "scene":
        if operation == "create":
            name, description = _parts(argument, 2)
            validate_tracking_name(name, "Scene name")
            key = name.casefold()
            if key in state.scenes:
                existing = state.scenes[key]
                if automatic and existing.description == description:
                    state.active_scenes.add(key)
                    return f"Scene {existing.name} already exists and is active."
                raise ValueError("A scene with that name already exists.")
            scene = Scene(name, description)
            scene.validate()
            state.scenes[key] = scene
            state.active_scenes.add(key)
            return f"Scene {name} created and activated."
        if operation in ("describe", "rename", "enter", "leave"):
            name, value = _parts(argument, 2)
            try:
                scene = _scene(state, name)
            except ValueError:
                if not (automatic and operation == "enter"):
                    raise
                # Entering an unrecorded scene implies it exists and is now in play.
                validate_tracking_name(name, "Scene name")
                scene = Scene(name, "Scene inferred from ongoing play.")
                scene.validate()
                state.scenes[name.casefold()] = scene
                state.active_scenes.add(name.casefold())
            if operation == "describe":
                scene.description = value
                scene.validate()
            elif operation == "rename":
                validate_tracking_name(value, "Scene name")
                old_key, new_key = scene.name.casefold(), value.casefold()
                if new_key != old_key and new_key in state.scenes:
                    raise ValueError("A scene with that name already exists.")
                scene.name = value
                if new_key != old_key:
                    del state.scenes[old_key]
                    state.scenes[new_key] = scene
                    if old_key in state.active_scenes:
                        state.active_scenes.remove(old_key)
                        state.active_scenes.add(new_key)
            else:
                reference = _reference(state, value)
                if operation == "enter":
                    if reference in scene.entities:
                        if automatic:
                            return f"Member is already in scene {scene.name}."
                        raise ValueError("That member is already in the scene.")
                    scene.entities.append(reference)
                else:
                    if reference not in scene.entities:
                        if automatic:
                            return f"Member is already absent from scene {scene.name}."
                        raise ValueError("That member is not in the scene.")
                    scene.entities.remove(reference)
            return f"Scene {scene.name} updated."
        scene = _scene(state, argument)
        key = scene.name.casefold()
        if operation == "activate":
            if key in state.active_scenes:
                if automatic:
                    return f"Scene {scene.name} is already active."
                raise ValueError("That scene is already active.")
            state.active_scenes.add(key)
        elif operation == "deactivate":
            if key not in state.active_scenes:
                if automatic:
                    return f"Scene {scene.name} is already inactive."
                raise ValueError("That scene is not active.")
            state.active_scenes.remove(key)
        elif operation == "delete":
            del state.scenes[key]
            state.active_scenes.discard(key)
        else:
            raise ValueError("Unsupported scene operation.")
        return f"Scene {scene.name} {operation}d."

    if category == "entity":
        if operation == "create":
            name, description = _parts(argument, 2)
            entity = Entity(name=name, description=description)
            entity.validate()
            if name.casefold() in state.entities:
                existing = state.entities[name.casefold()]
                if automatic and existing.description == description:
                    return f"Entity {existing.name} already exists."
                raise ValueError("An entity with that name already exists.")
            state.entities[name.casefold()] = entity
            return f"Entity {name} created."
        if operation == "set":
            name, field, value = _parts(argument, 3)
            entity = _entity(state, name)
            field = field.lower()
            if field == "description":
                entity.description = value
            elif field == "name":
                validate_tracking_name(value, "Entity name")
                old_key, new_key = entity.name.casefold(), value.casefold()
                if new_key != old_key and new_key in state.entities:
                    raise ValueError("An entity with that name already exists.")
                entity.name = value
                if new_key != old_key:
                    del state.entities[old_key]
                    state.entities[new_key] = entity
                    old_ref, new_ref = f"entity:{old_key}", f"entity:{new_key}"
                    if old_ref in state.party:
                        state.party.remove(old_ref)
                        state.party.add(new_ref)
                    for scene in state.scenes.values():
                        scene.entities = [new_ref if ref == old_ref else ref for ref in scene.entities]
            elif field in ("hp", "max_hp", "ac"):
                setattr(entity, field, _number(value))
            elif field.startswith(("stat:", "skill:")):
                kind, name = field.split(":", 1)
                name = name.strip()
                validate_tracking_name(name, f"{kind.title()} name")
                values = entity.stats if kind == "stat" else entity.skills
                existing = next((key for key in values if key.casefold() == name.casefold()), name)
                if value.lower() == "remove":
                    if existing not in values:
                        raise ValueError(f"That {kind} is not recorded.")
                    del values[existing]
                elif re.fullmatch(r"[+-]?[0-9]+", value):
                    values[existing] = int(value)
                else:
                    raise ValueError(f"{kind.title()} values must be integers or 'remove'.")
            elif field == "inventory_add":
                entity.inventory.append(value)
            elif field == "inventory_drop":
                index = next((i for i, item in enumerate(entity.inventory)
                              if item.casefold() == value.casefold()), None)
                if index is None:
                    raise ValueError("That item is not in the entity's inventory.")
                entity.inventory.pop(index)
            else:
                raise ValueError("Unsupported entity field.")
            entity.validate()
            return f"Entity {entity.name} updated."
        if operation == "delete":
            entity = _entity(state, argument)
            key = entity.name.casefold()
            reference = f"entity:{key}"
            del state.entities[key]
            state.party.discard(reference)
            for scene in state.scenes.values():
                if reference in scene.entities:
                    scene.entities.remove(reference)
            return f"Entity {entity.name} deleted from the campaign, scenes, and party."
        raise ValueError("Unsupported entity operation.")

    if category == "party" and operation in ("add", "remove"):
        reference = _reference(state, argument)
        if operation == "add":
            if reference in state.party:
                if automatic:
                    return "Member is already in the party."
                raise ValueError("That member is already in the party.")
            state.party.add(reference)
        else:
            if reference not in state.party:
                if automatic:
                    return "Member is already absent from the party."
                raise ValueError("That member is not in the party.")
            state.party.remove(reference)
        return "Party updated."
    raise ValueError("Unsupported tracking command.")


def _member(state: GameStateManager, reference: str) -> str:
    if reference.startswith("player:"):
        user_id = int(reference[len("player:"):])
        return f"<@{user_id}>: {character_summary(state.players[user_id])}"
    entity = state.entities[reference[len("entity:"):]]
    hp = f"{entity.hp if entity.hp is not None else '?'}/{entity.max_hp if entity.max_hp is not None else '?'}"
    ac = entity.ac if entity.ac is not None else "?"
    return (
        f"{entity.name}: {entity.description}; HP {hp}; AC {ac}; "
        f"stats {json.dumps(entity.stats, ensure_ascii=False)}; "
        f"skills {json.dumps(entity.skills, ensure_ascii=False)}; inventory {format_inventory(entity.inventory) or 'none'}"
    )


def describe_tracking_command(
    state: GameStateManager, category: str, operation: str, argument: str,
) -> str | None:
    if category == "scene" and operation in ("list", "show", "current"):
        if operation == "list":
            return "\n".join(
                f"{scene.name}{' [active]' if key in state.active_scenes else ''}: {scene.description}"
                for key, scene in state.scenes.items()
            ) or "No scenes recorded."
        if operation == "current" and argument:
            raise ValueError("Use `!dm scene current` without a scene name.")
        scenes = ([_scene(state, argument)] if operation == "show" and argument else
                  [state.scenes[key] for key in sorted(state.active_scenes)])
        return "\n\n".join(
            f"{scene.name}: {scene.description}\n" + "\n".join(
                _member(state, ref) for ref in scene.entities
            ) for scene in scenes
        ) or "No active scenes recorded."
    if category == "entity" and operation in ("list", "show"):
        if operation == "show":
            entity = _entity(state, argument)
            return _member(state, f"entity:{entity.name.casefold()}")
        return "\n".join(entity.name for entity in state.entities.values()) or "No entities recorded."
    if category == "party" and operation in ("list", "show"):
        return "\n".join(_member(state, ref) for ref in sorted(state.party)) or "The party is empty."
    return None


def tracking_context(state: GameStateManager) -> dict[str, object]:
    return {
        "scenes": [
            {"name": scene.name, "description": scene.description,
             "active": key in state.active_scenes,
             "members": [_member(state, ref) for ref in scene.entities]}
            for key, scene in state.scenes.items()
        ],
        "entities": [asdict(entity) for entity in state.entities.values()],
        "party": [_member(state, ref) for ref in sorted(state.party)],
        "players": [{"mention": f"<@{user_id}>", "name": player.name, "hp": player.health,
                     "max_hp": player.max_health, "mana": player.mana, "max_mana": player.max_mana,
                     "gold": player.gold, "xp": player.experience, "level": player.level}
                    for user_id, player in state.players.items()],
    }


def _player_stat_line(player) -> str:
    return (
        f"{player.name}: HP {player.health}/{player.max_health}; "
        f"mana {player.mana}/{player.max_mana}; gold {player.gold}"
    )


_stat_line_cache: dict[tuple, str] = {}


def verified_stats(state: GameStateManager, target: str = "") -> str:
    """Authoritative HP/mana (players) and HP (entities) from saved state, optionally for one target."""
    key = target.strip().casefold()
    lines = []
    for player in state.players.values():
        if key and key not in player.name.casefold():
            continue
        signature = (player.name, player.health, player.max_health, player.mana, player.max_mana, player.gold)
        line = _stat_line_cache.get(signature)
        if line is None:
            line = _stat_line_cache[signature] = _player_stat_line(player)
        lines.append(line)
    for entity in state.entities.values():
        if key and key not in entity.name.casefold():
            continue
        max_hp = entity.max_hp if entity.max_hp is not None else "?"
        lines.append(f"{entity.name}: HP {entity.hp if entity.hp is not None else '?'}/{max_hp}")
    if not lines:
        raise ValueError("No character or entity matches that name.")
    return "\n".join(lines)
