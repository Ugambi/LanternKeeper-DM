import asyncio
import copy
import json

import discord
from openai import OpenAIError

from src.discord_frontend import bot_context as app
from core.campaign_images import image_message
from core.campaign_tracking import (
    PROFILE_FIELDS, _player_stat_line, apply_model_tool,
    apply_tracking_change, describe_tracking_command, tracking_context, verified_stats,
)
from core.gamestate import ABILITIES, GameStateManager
from core.message_utils import message_chunks
from core.tracking_tools import (
    DIRECT_TOOLS, GOLD_MENTION, SCENE_SELECTION_TOOL, TRACKING_FORMAT, TRACKING_TOOLS, apply_scene_selection,
    gold_tracking_messages, scene_selection_messages, strip_stat_text,
)


async def ensure_active_scene(
    channel_id: int, state: GameStateManager, narrative: str, history: list[dict[str, str]],
    *, user_id: int,
) -> tuple[bool, str | None]:
    if state.active_scenes:
        return True, None
    change = await generate_scene_selection(channel_id, state, narrative, history, user_id=user_id)
    return bool(state.active_scenes), change


async def generate_scene_selection(
    channel_id: int, state: GameStateManager, narrative: str, history: list[dict[str, str]],
    *, user_id: int | None = None,
) -> str | None:
    messages = scene_selection_messages(state, narrative, history[-app.MAX_HISTORY_MESSAGES:],
                                        app.campaign_notes.get(str(channel_id)))
    if state.images:
        messages.append(image_message(state.images, app.current_model(channel_id, tools=True)))
    api_key = app.player_api_keys.get(user_id) if user_id is not None else None
    deadline = asyncio.get_running_loop().time() + app.STORY_TIMEOUT_SECONDS
    for attempt in range(2):
        try:
            response = await asyncio.wait_for(
                app.llm.chat.completions.create(
                    model=app.current_model(channel_id, tools=True), messages=messages,
                    tools=[SCENE_SELECTION_TOOL],
                    tool_choice={"type": "function", "function": {"name": "select_current_scene"}},
                    temperature=0.3, max_tokens=800,
                    extra_headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
                    audit_route="worldgen", audit_retry=bool(attempt),
                ),
                timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
            )
        except TimeoutError as exc:
            raise OpenAIError("Scene selection timed out.") from exc
        try:
            return apply_scene_selection(state, response)
        except ValueError as exc:
            if attempt:
                raise OpenAIError(f"Could not validate scene selection: {exc}") from exc
            app.logger.warning("Invalid scene selection for channel %s: %s; retrying", channel_id, exc)
            messages = [*messages, {"role": "user", "content": (
                f"The previous selection was invalid: {exc}. Call select_current_scene again "
                "with valid arguments. Use existing only for a name in the supplied scene list. "
                "For a known location not in that list, use new with a description, "
                "or unknown if the location is not established."
            )}]
    raise OpenAIError("Could not select the current scene.")


async def sync_gold(
    state: GameStateManager, narrative: str, player_text: str, model: str,
    *, headers: dict[str, str] | None = None, timeout: float | None = None,
) -> tuple[GameStateManager, list[str]]:
    """Focused pass that records gold gains/spending the narrative established."""
    gold_tool = next(tool for tool in TRACKING_TOOLS if tool["function"]["name"] == "update_character_gold")
    messages = gold_tracking_messages(state, narrative, player_text)
    request = app.llm.chat.completions.create(
        model=model, messages=messages, temperature=0, tools=[gold_tool], tool_choice="auto",
        extra_headers=headers,
        audit_route="state_extract",
    )
    response = await asyncio.wait_for(request, timeout=timeout) if timeout is not None else await request
    calls = (getattr(response.choices[0].message, "tool_calls", None) or []) if response.choices else []
    updated, changes = state, []
    for call in calls[:12]:
        function = getattr(call, "function", None)
        if getattr(function, "name", None) != "update_character_gold":
            continue
        candidate = copy.deepcopy(updated)
        try:
            changes.append(apply_model_tool(candidate, "update_character_gold", function.arguments))
        except (ValueError, TypeError) as exc:
            app.logger.warning("Rejected gold sync call: %s", exc)
            continue
        updated = candidate
    return updated, changes


def tracking_dashboard(state: GameStateManager, changes: list[str], *, show_stats: bool = True) -> str:
    # Only report what changed; full scene and party state is available via `!dm scene show`.
    lines = ["Tracking updates:", *[f"- {change}" for change in changes]] if changes else []
    if show_stats and state.players:
        # Same values and format as `!character stats`, so they always match the saved state.
        lines.append("Current stats:")
        lines.extend(f"- {_player_stat_line(player)}" for player in state.players.values())
    return "\n".join(lines)


async def handle_tracking_command(message: discord.Message, text: str) -> bool:
    channel_id = message.channel.id
    state = app.game_states.get(channel_id, GameStateManager())
    parts = text.split(maxsplit=3)
    category = parts[1].lower()
    operation = parts[2].lower() if len(parts) > 2 else "list"
    argument = parts[3].strip() if len(parts) > 3 else ""
    try:
        content = describe_tracking_command(state, category, operation, argument)
        if content is None:
            updated = copy.deepcopy(state)
            content = apply_tracking_change(updated, text)
            app.save_game_state(channel_id, updated)
    except ValueError as exc:
        await message.reply(str(exc), allowed_mentions=discord.AllowedMentions.none())
        return False
    except OSError:
        app.logger.exception("Could not save campaign tracking for channel %s", channel_id)
        await message.reply("Could not save campaign tracking; check the bot logs.")
        return False
    chunks = message_chunks(content)
    await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
    return True
