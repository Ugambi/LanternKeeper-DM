import base64
import copy
import hashlib
import io
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import discord
from openai import OpenAIError

from core.base_canon import MAX_FILE_BYTES, CanonError, load_canon
from core.character_management import (
    EquipmentExtraction, character_skill_choices, character_summary, create_character_from_data, learn_character_ability,
    extract_equipment, set_creation_character_field, update_character_inventory,
)
from src.discord_frontend import bot_context as app
from core.campaign_images import ImageError, MAX_IMAGE_BYTES, image_part
from core.character_options import class_options
from core.gamestate import ABILITIES, CHARACTER_CLASSES, CharacterStats, GameState, GameStateManager, PlayerState
from core.message_utils import format_inventory, message_chunks

@dataclass
class CharacterImport:
    requester_id: int
    owner_id: int
    campaign_dir: Path
    filename: str
    digest: str
    state: dict
    player: PlayerState
    ignored_additions: int
    expires_at: float


character_imports: dict[int, CharacterImport] = {}


def read_character_sheet(filename: str) -> tuple[dict, str]:
    if (
        not filename or filename in (".", "..")
        or any(char in filename for char in '<>:"/\\|?*\r\n')
        or Path(filename).suffix.casefold() != ".json"
    ):
        raise ValueError("Provide a JSON filename from BaseCanon/characters/pcs.")
    root = app.BASECANON_DIR
    directory = root / "characters"
    pcs = directory / "pcs"
    preferred = pcs / filename
    path = preferred if preferred.exists() or preferred.is_symlink() else directory / filename
    if root.is_symlink() or directory.is_symlink() or pcs.is_symlink() or path.is_symlink():
        raise ValueError("Character sheet paths must not be symbolic links.")
    try:
        if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
            raise ValueError("Character sheet must be inside BaseCanon/characters.")
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError(f"Character sheet exceeds {MAX_FILE_BYTES} bytes.")
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Character sheet must contain valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Character sheet must be a JSON object.")
    return data, hashlib.sha256(raw).hexdigest()


async def create_character(
    state: GameStateManager, user_id: int, data: dict, channel_id: int, requester_id: int,
    *, freeform_import: bool = False,
) -> tuple[PlayerState, EquipmentExtraction]:
    player = create_character_from_data(state, user_id, data, freeform_import=freeform_import)
    if "inventory" in data:
        equipment = EquipmentExtraction(player.inventory.copy())
    else:
        equipment = await extract_starting_equipment(player, channel_id, requester_id)
        player.inventory = equipment.inventory
        player.validate()
    return player, equipment


async def extract_starting_equipment(player: PlayerState, channel_id: int, user_id: int) -> EquipmentExtraction:
    api_key = app.player_api_keys.get(user_id)
    try:
        canon = load_canon(app.BASECANON_DIR, player.name, [player.name], app.current_model(channel_id), image_slots=0)
    except CanonError as exc:
        raise OpenAIError(f"Could not read BaseCanon: {exc}") from exc
    result = await extract_equipment(
        player, canon, app.current_model(channel_id), app.llm.chat.completions.create,
        extra_headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
        canon_ids=app.canon_ids_from_messages(canon),
        on_retry=lambda exc: app.logger.warning(
            "Invalid equipment extraction for channel %s: %s; retrying", channel_id, exc),
    )
    if result.ignored_additions:
        app.logger.warning("Ignored %s unmentioned equipment additions for channel %s after retry",
                           result.ignored_additions, channel_id)
    return result


async def handle_character_import(message: discord.Message, argument: str, state: GameStateManager) -> None:
    parts = [part.strip() for part in argument.split("|")]
    mention = re.fullmatch(r"<@!?([0-9]{1,20})>", parts[0]) if parts else None
    if (
        len(parts) not in (2, 3) or mention is None or int(mention.group(1)) == 0
        or (len(parts) == 3 and parts[2].lower() != "confirm")
    ):
        await message.reply("Use `!dm character import @user | filename.json [| confirm]`.")
        return
    channel_id = message.channel.id
    owner_id = int(mention.group(1))
    filename = parts[1]
    if owner_id in state.pending_checks:
        await message.reply("Resolve that player's pending check before importing a character.")
        return
    preview = None
    ignored_additions = 0
    campaign_dir = app.CAMPAIGN_DIR
    original_state = copy.deepcopy(state.to_dict())
    if len(parts) == 2:
        character_imports.pop(channel_id, None)
    try:
        data, digest = read_character_sheet(filename)
        updated = copy.deepcopy(state)
        existing = state.get_player(owner_id)
        if len(parts) == 3:
            proposal = character_imports.get(channel_id)
            if (
                proposal is None or proposal.requester_id != message.author.id
                or proposal.owner_id != owner_id or proposal.filename != filename
                or proposal.campaign_dir != app.CAMPAIGN_DIR or proposal.digest != digest
                or proposal.state != state.to_dict() or proposal.expires_at <= time.monotonic()
                or existing is None
            ):
                character_imports.pop(channel_id, None)
                await message.reply("Import preview missing or changed; request the replacement again.")
                return
            updated.delete_player(owner_id)
            player = copy.deepcopy(proposal.player)
            ignored_additions = proposal.ignored_additions
            player.validate()
            updated.players[owner_id] = player
            updated.character_exemptions.discard(owner_id)
        else:
            if existing is not None:
                updated.delete_player(owner_id)
            async with message.channel.typing():
                player, equipment = await create_character(
                    updated, owner_id, data, channel_id, message.author.id,
                    freeform_import=True,
                )
            ignored_additions = equipment.ignored_additions
            current = app.game_states.get(channel_id)
            current_state = current.to_dict() if current is not None else GameStateManager().to_dict()
            if (
                campaign_dir != app.CAMPAIGN_DIR or original_state != current_state
                or read_character_sheet(filename)[1] != digest
            ):
                raise ValueError("The campaign, state, or character sheet changed; try the import again.")
            if existing is not None:
                character_imports[channel_id] = CharacterImport(
                    requester_id=message.author.id, owner_id=owner_id,
                    campaign_dir=campaign_dir, filename=filename, digest=digest,
                    state=original_state, player=copy.deepcopy(player),
                    ignored_additions=ignored_additions,
                    expires_at=time.monotonic() + 600,
                )
                warning = (
                    "Some model-suggested equipment was ignored; check the inventory.\n"
                    if ignored_additions else ""
                )
                preview = (
                    f"Replacing {existing.name} is permanent and removes them from the party and scenes.\n"
                    f"{warning}Proposed replacement:\n{character_summary(player)}\n"
                    f"Confirm within 10 minutes with `!dm character import <@{owner_id}> | {filename} | confirm`."
                )
        if preview is None:
            app.save_game_state(channel_id, updated)
    except ValueError as exc:
        await message.reply(f"Could not import character: {exc}")
        return
    except OSError:
        app.logger.exception("Could not read or save character import for channel %s", channel_id)
        await message.reply("Could not read or save the character; check the bot logs.")
        return
    except OpenAIError:
        app.logger.exception("Could not extract imported character equipment for channel %s", channel_id)
        await message.reply("Could not identify starting equipment; no character was saved. Check the bot logs.")
        return
    if preview is not None:
        try:
            chunks = message_chunks(preview)
            await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
            for chunk in chunks[1:]:
                await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        except (aiohttp.ClientError, discord.HTTPException, OSError):
            character_imports.pop(channel_id, None)
            app.logger.exception("Could not deliver character import preview for channel %s", channel_id)
        return
    character_imports.pop(channel_id, None)
    warning = "Some model-suggested equipment was ignored; check the inventory.\n" if ignored_additions else ""
    chunks = message_chunks(f"Character imported for <@{owner_id}>:\n{warning}{character_summary(player)}")
    await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())


async def handle_dm_character_creation(message: discord.Message, action: str, argument: str) -> None:
    channel_id = message.channel.id
    state = app.game_states.get(channel_id, GameStateManager())
    if state.current_state != GameState.CHARACTER_CREATION and action not in {"help", "list", "show", "set"}:
        await message.reply("Creating and deleting characters is only available during character creation.")
        return
    if action == "help":
        await message.reply(
            "Use `!dm character list`, `!dm character show @user`, "
            "`!dm character create @user | Name | Class | STR DEX CON INT WIS CHA | Description | Race | Background [| Personality]`, "
            "`!dm character import @user | filename.json [| confirm]`, "
            "`!dm character set @user | field | value`, or `!dm character delete @user confirm`. "
            "Fields: name, class, race, background, alignment, description, personality, strength, dexterity, "
            "constitution, intelligence, wisdom, charisma, health, max_health, mana, max_mana, gold, xp, level, "
            "inventory, inventory_add, inventory_drop, learned_abilities. Use JSON arrays for inventory and learned abilities; "
            "`default` resets a maximum; `-` clears alignment or personality."
        )
        return
    if action == "import":
        await handle_character_import(message, argument, state)
        return
    if action == "list":
        if argument:
            await message.reply("Use `!dm character list`.")
            return
        content = "Characters:\n" + "\n".join(
            f"<@{user_id}>: {player.name} ({player.character_class.title()})"
            for user_id, player in state.players.items()
        ) if state.players else "No characters have been created."
        chunks = message_chunks(content)
        await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        return
    if action in {"create", "set"}:
        parts = [part.strip() for part in argument.split("|", 2 if action == "set" else -1)]
        target = parts[0]
    else:
        parts = []
        target = argument.removesuffix(" confirm").strip() if action == "delete" else argument.strip()
    mention = re.fullmatch(r"<@!?([0-9]{1,20})>", target)
    if not mention or int(mention.group(1)) == 0:
        await message.reply("Mention exactly one character owner.")
        return
    user_id = int(mention.group(1))
    if action == "show":
        player = state.get_player(user_id)
        if player is None:
            await message.reply("That user does not have a character in this campaign.")
            return
        chunks = message_chunks(f"<@{user_id}>:\n{character_summary(player)}")
        await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        return
    updated = copy.deepcopy(state)
    try:
        if action == "delete":
            if not argument.endswith(" confirm"):
                await message.reply("Deleting a character is permanent. Use `!dm character delete @user confirm`.")
                return
            updated.delete_player(user_id)
            result = "Character deleted."
        elif action == "set":
            if len(parts) != 3:
                raise ValueError("Use `!dm character set @user | field | value`.")
            player = updated.get_player(user_id)
            if player is None:
                raise ValueError("That user does not have a character in this campaign.")
            if user_id in updated.pending_checks:
                raise ValueError("Resolve that player's pending check before editing their character.")
            set_creation_character_field(player, parts[1].lower(), parts[2])
            result = f"Updated {player.name}'s {parts[1]}."
        elif action == "create":
            if not 7 <= len(parts) <= 8:
                raise ValueError("Use `!dm character create @user | Name | Class | STR DEX CON INT WIS CHA | Description | Race | Background [| Personality]`.")
            try:
                scores = [int(score) for score in parts[3].split()]
            except ValueError as exc:
                raise ValueError("Ability scores must be integers from 1 to 30.") from exc
            async with message.channel.typing():
                try:
                    player, equipment = await create_character(
                        updated, user_id, {
                            "name": parts[1], "class": parts[2], "scores": scores,
                            "description": parts[4], "race": parts[5], "background": parts[6],
                            "personality": parts[7] if len(parts) == 8 else "",
                        }, channel_id, message.author.id,
                    )
                except OpenAIError:
                    app.logger.exception("Could not extract starting equipment for channel %s", channel_id)
                    await message.reply("Could not identify starting equipment; no character was saved. Check the bot logs and retry.")
                    return
            warning = (
                " Some model-suggested equipment was ignored; check the inventory."
                if equipment.ignored_additions else ""
            )
            result = f"Character created for <@{user_id}>.{warning}\n{character_summary(player)}"
        else:
            raise ValueError("Use `!dm character help`.")
    except ValueError as exc:
        await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
        return
    try:
        app.save_game_state(channel_id, updated)
    except OSError:
        app.logger.exception("Could not save DM character changes for channel %s", channel_id)
        await message.reply("Could not save character changes; check the bot logs.")
        return
    chunks = message_chunks(result)
    await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())


async def handle_character_command(message: discord.Message, text: str) -> bool | None:
    parts = text.split(maxsplit=2)
    action = parts[1].lower() if len(parts) > 1 else "help"
    channel_id = message.channel.id
    state = app.game_states.get(channel_id, GameStateManager())
    if action == "create":
        if len(parts) != 3:
            await message.reply(
                "Use `!character create Name | Class | STR DEX CON INT WIS CHA"
                " | Description | Race | Background [| Personality]`. "
                "Description, race, and background are required."
            )
            return
        fields = [field.strip() for field in parts[2].split("|")]
        if not 6 <= len(fields) <= 7:
            await message.reply(
                "Use `!character create Name | Class | STR DEX CON INT WIS CHA"
                " | Description | Race | Background [| Personality]`. "
                "Description, race, and background are required."
            )
            return
        try:
            scores = [int(score) for score in fields[2].split()]
        except ValueError:
            await message.reply("Ability scores must be integers from 1 to 30.")
            return
        updated = copy.deepcopy(state)
        try:
            async with message.channel.typing():
                player, equipment = await create_character(
                    updated, message.author.id, {
                        "name": fields[0], "class": fields[1], "scores": scores,
                        "description": fields[3], "race": fields[4], "background": fields[5],
                        "personality": fields[6] if len(fields) == 7 else "",
                    }, channel_id, message.author.id,
                )
        except ValueError as exc:
            await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
            return
        except OpenAIError:
            app.logger.exception("Could not extract starting equipment for channel %s", channel_id)
            await message.reply(
                "Could not identify your starting equipment; no character was saved. "
                "Check the bot logs and retry."
            )
            return
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not save character for channel %s", channel_id)
            await message.reply("Could not save your character; check the bot logs.")
            return
        warning = (
            "Some model-suggested equipment was ignored because it was not mentioned in your "
            "description or background. Check and update `!character inventory`.\n"
            if equipment.ignored_additions else ""
        )
        chunks = message_chunks(
            f"Character created:\n{warning}{character_summary(player)}\n"
            "Customize your starting inventory with `!character inventory add <item>` "
            "or `!character inventory drop <item>`."
        )
        await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
    elif action == "delete":
        player = state.get_player(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
            return
        if len(parts) == 2:
            await message.reply(
                "Deleting your character is permanent. Use `!character delete confirm` to proceed."
            )
            return
        if parts[2].strip().lower() != "confirm":
            await message.reply("Use `!character delete confirm` to delete your character.")
            return
        updated = copy.deepcopy(state)
        try:
            updated.delete_player(message.author.id)
        except ValueError as exc:
            await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not delete character for channel %s", channel_id)
            await message.reply("Could not delete your character; check the bot logs.")
            return
        await message.reply("Character deleted.", allowed_mentions=discord.AllowedMentions.none())
    elif action == "edit" and len(parts) == 2:
        player = state.get_player(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
            return
        await message.reply(
            f"Character edit not implemented yet for {player.name}.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    elif action == "list" and len(parts) == 2:
        if not state or not state.players:
            await message.reply("No characters have been created in this campaign.")
            return
        content = "Characters in this campaign:\n" + "\n".join(player.name for player in state.players.values())
        chunks = message_chunks(content)
        await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
    elif action in ("sheet", "stats") and len(parts) == 2:
        player = state.get_player(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
        else:
            chunks = message_chunks(character_summary(player))
            picture = (
                {"file": discord.File(io.BytesIO(base64.b64decode(player.image)), filename="character.png")}
                if player.image else {}
            )
            await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none(), **picture)
            for chunk in chunks[1:]:
                await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
    elif action == "inventory":
        player = state.get_player(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
            return
        args = parts[2].split(maxsplit=1) if len(parts) == 3 else []
        if not args or (len(args) == 1 and args[0].lower() == "show"):
            content = f"Your inventory: {format_inventory(player.inventory)}" if player.inventory else "Your inventory is empty."
            chunks = message_chunks(content)
            await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
            for chunk in chunks[1:]:
                await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
            return
        if len(args) != 2 or args[0].lower() not in ("add", "drop"):
            await message.reply("Use `!character inventory [show|add <item>|drop <item>]`.")
            return
        item = args[1].strip()
        updated = copy.deepcopy(state)
        try:
            changed = update_character_inventory(updated.players[message.author.id], args[0].lower(), item)
        except ValueError as exc:
            error = str(exc)
            if error == "That item is not in the character's inventory.":
                error = "That item is not in your inventory."
            await message.reply(error)
            return
        result = (f"Added {changed} to your inventory." if args[0].lower() == "add"
                  else f"Dropped {changed} from your inventory.")
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not save inventory for channel %s", channel_id)
            await message.reply("Could not save your inventory; check the bot logs.")
            return
        await message.reply(result, allowed_mentions=discord.AllowedMentions.none())
    elif action in ("skills", "learn"):
        player = state.get_player(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
            return
        if action == "skills" and len(parts) == 2:
            chunks = message_chunks(character_skill_choices(player))
            await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
            for chunk in chunks[1:]:
                await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
            return
        if action != "learn" or len(parts) != 3:
            await message.reply("Use `!character skills` or `!character learn <name>`.")
            return
        updated = copy.deepcopy(state)
        try:
            choice = learn_character_ability(updated.players[message.author.id], parts[2])
        except ValueError as exc:
            await message.reply(str(exc))
            return
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not save learned ability for channel %s", channel_id)
            await message.reply("Could not save your choice; check the bot logs.")
            return
        await message.reply(f"Learned {choice}.", allowed_mentions=discord.AllowedMentions.none())
    elif action == "image":
        arg = parts[2].strip() if len(parts) == 3 else ""
        mention = re.match(r"<@!?([0-9]{1,20})>\s*(.*)", arg)
        target_id, arg = (int(mention.group(1)), mention.group(2).strip()) if mention else (message.author.id, arg)
        if target_id != message.author.id and not (
            message.author.guild_permissions.manage_guild or message.author.id in state.dm_users
        ):
            await message.reply("Only DMs can set another player's character image.")
            return
        if state.get_player(target_id) is None:
            await message.reply("That user has no character in this campaign.")
            return
        attachments = [a for a in message.attachments if (a.content_type or "").startswith("image/")]
        if arg.lower() != "clear" and len(attachments) != 1:
            await message.reply(
                "Attach one PNG, JPEG, or WebP image: `!character image` (yours), "
                "`!character image <@user>` (DM only), or `!character image clear`."
            )
            return
        updated = copy.deepcopy(state)
        player = updated.players[target_id]
        try:
            if arg.lower() == "clear":
                player.image = ""
            else:
                if attachments[0].size > MAX_IMAGE_BYTES:
                    raise ImageError("Each image must be no larger than 5 MiB.")
                data = await attachments[0].read()
                image_part(data)
                player.image = base64.b64encode(data).decode("ascii")
            player.validate()
        except ValueError as exc:
            await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not save character image for channel %s", channel_id)
            await message.reply("Could not save the character image; check the bot logs.")
            return
        await message.reply(
            f"{player.name}'s image {'cleared' if not player.image else 'saved'}.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    elif action in ("description", "personality"):
        if len(parts) != 3:
            await message.reply(f"Use `!character {action} <text>`.")
            return
        if state.get_player(message.author.id) is None:
            await message.reply("You don't have a character in this campaign.")
            return
        updated = copy.deepcopy(state)
        player = updated.players[message.author.id]
        setattr(player, action, parts[2].strip())
        try:
            player.validate()
        except ValueError as exc:
            await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            app.save_game_state(channel_id, updated)
        except OSError:
            app.logger.exception("Could not save character %s for channel %s", action, channel_id)
            await message.reply(f"Could not save your character {action}; check the bot logs.")
            return
        await message.reply(f"Character {action} updated.")
    elif action == "roll" and len(parts) == 3:
        ability = parts[2].strip().lower()
        player = state.get_player(message.author.id)
        pending = state.pending_checks.get(message.author.id)
        if player is None:
            await message.reply("You don't have a character in this campaign.")
        elif ability not in ABILITIES:
            await message.reply(f"Choose an ability: {', '.join(ABILITIES)}.")
        elif pending and ability != pending.ability:
            await message.reply(f"Your pending action requires `!character roll {pending.ability}`.")
        elif pending and pending.result is not None:
            await message.reply(f"Using your saved roll: {pending.result}")
            return True
        else:
            roll = random.randint(1, 20)
            modifier = player.modifier(ability)
            result = f"{ability.title()} check: {roll} {modifier:+d} = {roll + modifier}."
            if pending:
                updated = copy.deepcopy(state)
                updated.pending_checks[message.author.id].result = result
                try:
                    app.save_game_state(channel_id, updated)
                except OSError:
                    app.logger.exception("Could not save roll for channel %s", channel_id)
                    await message.reply("Could not save your roll; check the bot logs.")
                    return
            event = {"role": "user", "content": f"Bot-rolled check for {player.name}: {result}"}
            history = app.campaign_sessions.setdefault(
                channel_id,
                [app.DM_PERSONA.copy()]
                + app.campaign_transcripts.get(str(channel_id), [])[-app.MAX_HISTORY_MESSAGES:],
            )
            history.append(event)
            app.campaign_transcripts.setdefault(str(channel_id), []).append(event)
            await message.reply(result)
            if pending:
                return True
    else:
        await message.reply(
            "Commands: `!character create Name | Class | STR DEX CON INT WIS CHA "
            "| Description | Race | Background [| Personality]`, `!character sheet`, `!character stats`, "
            "`!character list`, `!character delete`, `!character edit`, "
            "`!character description <text>`, `!character personality <text>`, "
            "`!character image` (attach a PNG/JPEG/WebP; `clear` removes it; DMs may add `<@user>`), "
            "`!character inventory [show|add <item>|drop <item>]`, `!character skills`, "
            "`!character learn <name>`, `!character roll <ability>`. "
            "Description, race, and background are required for creation. Classes: "
            + ", ".join(CHARACTER_CLASSES) + "."
        )
