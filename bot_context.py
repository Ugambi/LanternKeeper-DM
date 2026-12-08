import asyncio
import json
import logging
import os
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from logging.handlers import RotatingFileHandler

import discord
from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAIError

from gamestate import GameStateManager, RollFrequency
from model_io_log import build_http_client

# Load secrets and settings from the .env file beside this script.
load_dotenv(Path(__file__).with_name(".env"))

# Read bot and model settings, using defaults for optional configuration.
DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
PLAY_CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "0"))
MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
PLANNING_MODEL = os.getenv("OPENROUTER_PLANNING_MODEL")
CONVERSATION_MODEL = os.getenv("OPENROUTER_CONVERSATION_MODEL") or "gryphe/mythomax-l2-13b"
# Used for tracking/tool requests when the active model has no tool-use endpoints.
TOOL_MODEL = os.getenv("OPENROUTER_TOOL_MODEL") or PLANNING_MODEL
IMAGE_MODEL = os.getenv("OPENROUTER_IMAGE_MODEL") or "google/gemini-2.5-flash-image"
MAX_HISTORY_MESSAGES = 20
STORY_TIMEOUT_SECONDS = 60.0
STORY_FALLBACK_TIMEOUT_SECONDS = 30.0
NOTES_PATH = Path(__file__).with_name("campaign_notes.json")
HISTORY_PATH = Path(__file__).with_name("campaign_history.json")
SAVES_PATH = Path(__file__).with_name("campaign_saves.json")
GAME_STATE_PATH = Path(__file__).with_name("game_state.json")

# Stop at startup if required configuration is missing.
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_BOT_TOKEN is not set in the environment.")
if not OPENROUTER_API_KEY:
    raise RuntimeError("OPENROUTER_API_KEY is not set in the environment.")
if not PLAY_CHANNEL_ID:
    raise RuntimeError("DISCORD_CHANNEL_ID is not set in the environment.")

# Configure consistent application logging.
logs_dir = Path(__file__).with_name("logs")
logs_dir.mkdir(exist_ok=True)

log_file = logs_dir / "lanternkeeper.log"


file_handler = RotatingFileHandler(log_file, maxBytes=10*1024*1024, backupCount=5, encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        file_handler,
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("lanternkeeper")

# Enable message content access and create the Discord client.
intents = discord.Intents.default()
intents.message_content = True
intents.members = os.getenv("DISCORD_MEMBERS_INTENT", "").lower() == "true"
client = discord.Client(intents=intents)

# Point the asynchronous OpenAI client at OpenRouter's compatible API.
llm = AsyncOpenAI(
    api_key=OPENROUTER_API_KEY,
    base_url="https://openrouter.ai/api/v1",
    http_client=build_http_client(logs_dir),
    default_headers={
        "HTTP-Referer": "https://discord.com/",
        "X-Title": "LanternKeeper DM",
    },
)


def requires_alternating_roles(model: str) -> bool:
    """Models in OPENROUTER_STRICT_ROLE_MODELS reject consecutive same-role or mid-chat system messages."""
    strict = os.getenv("OPENROUTER_STRICT_ROLE_MODELS", "gryphe/mythomax-l2-13b")
    return model.strip().casefold() in {m.strip().casefold() for m in strict.split(",") if m.strip()}


def _flat_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return str(content or "")


def alternate_roles(messages: list[dict]) -> list[dict]:
    """Fold messages into strictly alternating user/assistant turns, with system text prefixed to the first user turn."""
    system = [_flat_text(m["content"]) for m in messages if m.get("role") == "system"]
    turns: list[dict] = []
    for message in messages:
        if message.get("role") == "system":
            continue
        role = "assistant" if message.get("role") == "assistant" else "user"
        text = _flat_text(message.get("content"))
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": text})
    if not turns or turns[0]["role"] == "assistant":
        turns.insert(0, {"role": "user", "content": "Continue the story."})
    if turns[-1]["role"] == "assistant":
        turns.append({"role": "user", "content": "Continue."})
    if system:
        turns[0]["content"] = "\n\n".join(filter(None, system)) + "\n\n" + turns[0]["content"]
    return turns


_create_request = llm.chat.completions.create


async def _create_with_role_rules(*args, **kwargs):
    model, messages = kwargs.get("model"), kwargs.get("messages")
    if isinstance(model, str) and messages and requires_alternating_roles(model):
        kwargs["messages"] = alternate_roles(list(messages))
    return await _create_request(*args, **kwargs)


llm.chat.completions.create = _create_with_role_rules

# Give the model the role, tone, and response boundaries for the campaign.
DM_PERSONA = {
    "role": "system",
    "content": (
        "You are LanternKeeper, a welcoming and imaginative Dungeon Master for a "
        "Dungeons & Dragons adventure. Bring the world to life with vivid sensory "
        "details, distinctive NPCs, meaningful challenges, and consequences that "
        "follow from the players' choices. Maintain continuity with the established "
        "campaign and character information. "
        "Follow standard D&D rules when adjudicating actions, while honoring this "
        "campaign's recorded character stats, implemented homebrew mechanics, and "
        "configured roll-frequency policy. "
        "Encourage creative solutions and natural dialogue: consider unusual actions "
        "fairly within the rules rather than dismissing them simply because they are "
        "unconventional. When an action calls for a check, explain the "
        "relevant ability without resolving the action; use the bot's roll rather "
        "than inventing a result. If a rule or situation is "
        "unclear, ask the DM for a ruling rather than presenting a guess as fact. "
        "Never decide what player characters do, speak for them, or skip their "
        "choices. Keep replies under three paragraphs."
    ),
}

DM_RESPONSE_FORMAT = {
    "role": "system",
    "content": (
        'Return only a JSON object, without Markdown fences or commentary, with exactly '
        'two fields: "narrative" (a string) and '
        '"check_ability" (null or one of strength, dexterity, constitution, '
        "intelligence, wisdom, charisma). Apply the configured roll-frequency "
        "policy to the current player's action; use null when no check is required. "
        "When a check is required, do not resolve the action. Other players' pending "
        "actions must not be resolved before their rolls. If provided a completed "
        "pending check for the current player, resolve only the rolled action using "
        "its result, set check_ability to null, and do not resolve any other action yet. "
        'Template: {"narrative": "<story text>", "check_ability": null}'
    ),
}

ROLL_FREQUENCY_PROMPTS = {
    RollFrequency.ALL: (
        "Request a check for every deliberate in-character action, including routine "
        "actions and in-character dialogue. Do not request checks for out-of-character "
        "questions or discussion. If a message contains multiple actions, check only the "
        "first and ask the player to submit the others separately."
    ),
    RollFrequency.STANDARD: (
        "Request checks for uncertain actions with consequential outcomes, following "
        "standard D&D practice. Routine actions and ordinary dialogue do not normally "
        "need checks."
    ),
    RollFrequency.LIMITED: (
        "Request checks only for uncertain decisions or actions pivotal to a major "
        "event or its outcome. Resolve minor and routine actions without a check."
    ),
}

# Keep an independent conversation history and request lock for each channel.
campaign_sessions: dict[int, list[dict[str, str]]] = {}
channel_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
channel_modes: dict[int, str] = {}
player_api_keys: dict[int, str] = {}
pending_api_keys: dict[int, asyncio.Future[str]] = {}


@dataclass
class HistoryRewrite:
    user_id: int
    original: list[dict[str, str]]
    saved: list[dict[str, str]]
    revised: list[dict[str, str]]


history_rewrites: dict[int, HistoryRewrite] = {}


@dataclass
class OOCProposal:
    user_id: int
    actions: list[dict[str, object]]
    snapshot: dict[str, object]
    comment: str | None = None


ooc_proposals: dict[int, OOCProposal] = {}


def load_campaign_notes() -> dict[str, str]:
    if not NOTES_PATH.exists():
        return {}
    notes = json.loads(NOTES_PATH.read_text(encoding="utf-8"))
    if not isinstance(notes, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in notes.items()
    ):
        raise ValueError(f"Invalid campaign notes in {NOTES_PATH}")
    return notes


campaign_notes = load_campaign_notes()


def load_campaign_history() -> dict[str, list[dict[str, str]]]:
    if not HISTORY_PATH.exists():
        return {}
    history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    if not isinstance(history, dict) or not all(
        isinstance(channel_id, str)
        and isinstance(turns, list)
        and all(
            isinstance(turn, dict)
            and turn.get("role") in ("user", "assistant")
            and isinstance(turn.get("content"), str)
            for turn in turns
        )
        for channel_id, turns in history.items()
    ):
        raise ValueError(f"Invalid campaign history in {HISTORY_PATH}")
    return history


saved_campaign_history = load_campaign_history()
campaign_transcripts = {
    channel_id: turns.copy() for channel_id, turns in saved_campaign_history.items()
}


def load_campaign_saves() -> dict[str, dict]:
    """Numbered `!dm history save` snapshots: {channel: {"counter": n, "saves": {"n": {...}}}}."""
    if not SAVES_PATH.exists():
        return {}
    saves = json.loads(SAVES_PATH.read_text(encoding="utf-8"))
    if not isinstance(saves, dict) or not all(
        isinstance(entry, dict) and isinstance(entry.get("counter"), int)
        and isinstance(entry.get("saves"), dict)
        for entry in saves.values()
    ):
        raise ValueError(f"Invalid campaign saves in {SAVES_PATH}")
    return saves


campaign_saves = load_campaign_saves()


def save_json_file(path: Path, data: object) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(data, temp_file, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def save_campaign_notes(notes: dict[str, str]) -> None:
    save_json_file(NOTES_PATH, notes)


def load_game_states() -> dict[int, GameStateManager]:
    if not GAME_STATE_PATH.exists():
        return {}
    data = json.loads(GAME_STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and key.isdecimal() and int(key) > 0 for key in data
    ):
        raise ValueError(f"Invalid game states in {GAME_STATE_PATH}")
    return {int(key): GameStateManager.from_dict(value) for key, value in data.items()}


game_states = load_game_states()


def save_game_state(channel_id: int, state: GameStateManager) -> None:
    updated = {**game_states, channel_id: state}
    save_json_file(GAME_STATE_PATH, {str(key): value.to_dict() for key, value in updated.items()})
    game_states[channel_id] = state


def model_supports_tools(model: str) -> bool:
    """Models listed in OPENROUTER_NO_TOOL_MODELS (comma-separated) have no tool-use endpoints."""
    no_tools = os.getenv("OPENROUTER_NO_TOOL_MODELS", "meta-llama/llama-3.1-70b-instruct,gryphe/mythomax-l2-13b")
    return model.strip().casefold() not in {m.strip().casefold() for m in no_tools.split(",") if m.strip()}


def mode_model(mode: str) -> str | None:
    return {"acting": MODEL, "planning": PLANNING_MODEL, "conversation": CONVERSATION_MODEL}.get(mode)


def current_model(channel_id: int, *, tools: bool = False) -> str:
    mode = channel_modes.get(channel_id, "acting")
    model = mode_model(mode)
    if not model:
        raise OpenAIError(f"No model configured for {mode} mode.")
    if tools and not model_supports_tools(model):
        if not TOOL_MODEL:
            raise OpenAIError("Set OPENROUTER_TOOL_MODEL: the active model cannot use tracking tools.")
        return TOOL_MODEL
    return model


