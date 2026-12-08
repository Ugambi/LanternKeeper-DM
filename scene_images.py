import base64
import io
import re

import discord
from openai import OpenAIError

import bot_context as app

# Matches "!dm image [details]" and requests like "show me an image of the current scene".
IMAGE_REQUEST = re.compile(
    r"^\s*(?:!dm\s+image\b(?P<extra>.*)|(?P<natural>(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:show|give|generate|draw|create|paint|make|illustrate|render)\b.{0,40}?"
    r"\b(?:image|picture|illustration|painting|drawing|artwork)\b.*))$",
    re.IGNORECASE | re.DOTALL,
)
IMAGE_WORDS = re.compile(
    r"\b(?:show|display|give|generate|draw|create|paint|make|illustrate|render|picture|visuali[sz]e)\b"
    r".{0,60}?\b(?:image|picture|illustration|painting|drawing|artwork|portrait|map|visual)\b",
    re.IGNORECASE | re.DOTALL,
)
MAX_SCENE_CHARS = 3000


def image_request(text: str) -> str | None:
    """Return what to illustrate ("" for the current scene) when the text asks for an image."""
    match = IMAGE_REQUEST.match(text)
    if not match:
        return None
    return (match.group("extra") if match.group("extra") is not None else match.group("natural")).strip()


def extract_image(response: object) -> bytes | None:
    for choice in getattr(response, "choices", None) or []:
        message = choice.message
        images = getattr(message, "images", None) or (getattr(message, "model_extra", None) or {}).get("images")
        for image in images or []:
            url = (image.get("image_url") or {}).get("url", "") if isinstance(image, dict) else ""
            if url.startswith("data:") and "," in url:
                return base64.b64decode(url.split(",", 1)[1])
    return None


def recent_history(channel_id: int) -> list[dict[str, str]]:
    history = app.campaign_sessions.get(channel_id) or app.campaign_transcripts.get(str(channel_id), [])
    return [turn for turn in history if turn["role"] in ("user", "assistant")]


def wants_image(text: str) -> bool:
    return bool(IMAGE_WORDS.search(text))


def campaign_context(channel_id: int) -> str:
    """Saved campaign facts: party details, scene, tracked entities, overrides, notes."""
    state = app.game_states.get(channel_id)
    lines: list[str] = []
    if state is not None:
        for key in state.active_scenes:
            tracked = state.scenes.get(key)
            if tracked is None:
                continue
            members = [_member_detail(state, ref) for ref in tracked.entities]
            lines.append(
                f"Location/setting: {tracked.name}. {_clip(tracked.description, 600)}"
                + (f"\nPresent: {'; '.join(filter(None, members))}" if members else "")
            )
        if state.players:
            lines.append("Player characters:\n" + "\n".join(
                _clip(_player_detail(player), 700) for player in state.players.values()
            ))
        listed = {ref for key in state.active_scenes if key in state.scenes for ref in state.scenes[key].entities}
        others = [
            f"{entity.name}: {entity.description}" for key, entity in state.entities.items()
            if entity.description and f"entity:{key}" in listed
        ]
        if others:
            lines.append("Other characters and creatures: " + _clip("; ".join(others), 1200))
        if state.event_overrides:
            lines.append("Event overrides (oldest first): " + _clip(
                " | ".join(override.instructions for override in state.event_overrides), 1000))
        if state.instructions:
            lines.append(f"Campaign setting and tone: {_clip(' '.join(state.instructions), 800)}")
    notes = app.campaign_notes.get(str(channel_id))
    if notes:
        lines.append(f"Campaign notes: {_clip(notes, 800)}")
    return "\n\n".join(lines)


def scene_prompt(channel_id: int, extra: str) -> str | None:
    """Static fallback prompt built without a text model."""
    turns = recent_history(channel_id)
    narration = [turn["content"] for turn in turns if turn["role"] == "assistant"]
    if not narration:
        return None
    lines = [
        "Illustrate the following moment from a fantasy tabletop RPG as a single cinematic "
        "painting. Be faithful to every detail below: depict the listed characters with their "
        "described appearance, race, class and gear, in the stated setting. Newer event "
        "overrides take precedence over older details. Do not add text, captions, or UI.",
        f"Current scene (latest narration):\n{_clip(narration[-1], MAX_SCENE_CHARS)}",
    ]
    if narration[-4:-1]:
        lines.append("Earlier narration for context:\n" + _clip("\n---\n".join(narration[-4:-1]), 2000))
    lines.append(campaign_context(channel_id))
    if extra:
        lines.append(f"Additional requested details: {_clip(extra, 500)}")
    return "\n\n".join(line for line in lines if line)


def _clip(text: str, limit: int) -> str:
    text = str(text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _player_detail(player) -> str:
    parts = [
        f"{player.name} — {player.race} {player.character_class}, level {player.level}".strip(),
        f"appearance: {player.description}" if player.description else "",
        f"background: {player.background}" if player.background else "",
        f"personality: {player.personality}" if player.personality else "",
        f"alignment: {player.alignment}" if player.alignment else "",
        f"abilities: {', '.join(player.learned_abilities)}" if player.learned_abilities else "",
        f"HP {player.health}/{player.max_health}, gold {player.gold}",
        f"carrying: {', '.join(player.inventory[:12])}" if player.inventory else "",
    ]
    return "; ".join(part for part in parts if part)


def _member_detail(state, reference: str) -> str:
    kind, _, key = reference.partition(":")
    if kind == "player":
        player = state.players.get(int(key)) if key.isdigit() else None
        return player.name if player else ""
    entity = state.entities.get(key)
    return f"{entity.name} ({entity.description})" if entity and entity.description else (entity.name if entity else "")


async def compose_image_prompt(channel_id: int, request: str) -> str | None:
    """Have the current model draw on history and party details to write a precise image prompt."""
    turns = [
        {"role": turn["role"], "content": _clip(turn["content"], 2500)}
        for turn in recent_history(channel_id)[-app.MAX_HISTORY_MESSAGES:]
    ]
    system = (
        "You write prompts for an image-generation model for a fantasy tabletop RPG campaign. "
        "Using the conversation so far and the campaign data below, infer exactly what the request "
        "refers to (e.g. a map, location, creature, item or the current scene), including details "
        "established earlier in the conversation, and the characters' described appearance and gear "
        "where they appear. Reply with only the final image prompt: a single detailed visual "
        "description of at most 250 words, with no text, captions or UI in the image.\n\n"
        + (campaign_context(channel_id) or "No saved campaign data.")
    )
    response = await app.llm.chat.completions.create(
        model=app.current_model(channel_id),
        messages=[{"role": "system", "content": system}, *turns,
                  {"role": "user", "content": f"Image request: {request}"}],
    )
    content = (response.choices[0].message.content or "").strip() if response.choices else ""
    return content or None


async def handle_image_request(message: discord.Message, extra: str, *, request: str | None = None) -> None:
    channel_id = message.channel.id
    subject = (request or extra).strip() or "the current scene"
    if not recent_history(channel_id) and subject == "the current scene":
        await message.reply("There is no scene to illustrate yet.")
        return
    try:
        async with message.channel.typing():
            prompt = None
            try:
                prompt = await compose_image_prompt(channel_id, subject)
            except OpenAIError:
                app.logger.warning("Could not compose an image prompt for channel %s", channel_id, exc_info=True)
            prompt = prompt or scene_prompt(channel_id, extra) or subject
            response = await app.llm.chat.completions.create(
                model=app.IMAGE_MODEL,
                messages=[{"role": "user", "content": prompt}],
                extra_body={"modalities": ["image", "text"]},
            )
    except OpenAIError:
        app.logger.exception("Image generation failed for channel %s", channel_id)
        await message.reply("I couldn't generate an image right now. Please try again.")
        return
    data = extract_image(response)
    if data is None:
        app.logger.warning("Image model %s returned no image for channel %s", app.IMAGE_MODEL, channel_id)
        await message.reply("The image model didn't return an image. Try again or adjust your request.")
        return
    await message.reply(file=discord.File(io.BytesIO(data), filename="scene.png"))
