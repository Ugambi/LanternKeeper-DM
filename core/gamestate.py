import copy
import math
from dataclasses import asdict, dataclass, field
from enum import Enum

from core.campaign_images import MAX_IMAGES, validate_image
from core.character_options import XP_THRESHOLDS, class_options
from core.starter_kits import starter_inventory

ABILITIES = ("strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma")
DESCRIPTION_MAX_LENGTH = 5000
BACKGROUND_MAX_LENGTH = 5000
DETAIL_MAX_LENGTH = 1000
CHARACTER_CLASSES = (
    "barbarian", "bard", "cleric", "druid", "fighter", "monk",
    "paladin", "ranger", "rogue", "sorcerer", "warlock", "wizard",
)


class GameState(Enum):
    CHARACTER_CREATION = 1
    PROLOGUE = 2
    CHAPTER_ONE = 3
    CHAPTER_TWO = 4
    CHAPTER_THREE = 5
    EPILOGUE = 6


class RollFrequency(str, Enum):
    ALL = "all"
    STANDARD = "standard"
    LIMITED = "limited"


def validate_tracking_name(name: object, label: str) -> None:
    if (
        not isinstance(name, str) or not name.strip() or name != name.strip()
        or len(name) > 80 or any(char in name for char in "\r\n|")
    ):
        raise ValueError(f"{label} must be 1-80 characters without line breaks or '|'.")


@dataclass
class Entity:
    name: str
    description: str = ""
    hp: int | None = None
    max_hp: int | None = None
    ac: int | None = None
    stats: dict[str, int] = field(default_factory=dict)
    skills: dict[str, int] = field(default_factory=dict)
    inventory: list[str] = field(default_factory=list)

    def validate(self) -> None:
        validate_tracking_name(self.name, "Entity name")
        if (
            not isinstance(self.description, str) or len(self.description) > DESCRIPTION_MAX_LENGTH
            or any(char in self.description for char in "\r\n")
        ):
            raise ValueError("Invalid entity description.")
        for value in (self.hp, self.max_hp, self.ac):
            if value is not None and (type(value) is not int or not 0 <= value <= 1000000):
                raise ValueError("Entity HP and AC must be nonnegative integers or unknown.")
        if self.hp is not None and self.max_hp is not None and self.hp > self.max_hp:
            raise ValueError("Entity HP cannot exceed maximum HP.")
        for label, values in (("Stat", self.stats), ("Skill", self.skills)):
            if not isinstance(values, dict) or len(values) > 100:
                raise ValueError(f"Invalid entity {label.lower()}s.")
            for name, score in values.items():
                validate_tracking_name(name, f"{label} name")
                if type(score) is not int or not -1000000 <= score <= 1000000:
                    raise ValueError(f"{label} values must be integers.")
            if len({name.casefold() for name in values}) != len(values):
                raise ValueError(f"Duplicate entity {label.lower()} names.")
        if not isinstance(self.inventory, list) or len(self.inventory) > 100:
            raise ValueError("Invalid entity inventory.")
        for item in self.inventory:
            validate_tracking_name(item, "Inventory item")


@dataclass
class Scene:
    name: str
    description: str = ""
    entities: list[str] = field(default_factory=list)

    def validate(self) -> None:
        validate_tracking_name(self.name, "Scene name")
        if (
            not isinstance(self.description, str) or len(self.description) > DESCRIPTION_MAX_LENGTH
            or any(char in self.description for char in "\r\n")
        ):
            raise ValueError("Invalid scene description.")
        if (
            not isinstance(self.entities, list) or not all(isinstance(item, str) for item in self.entities)
            or len(self.entities) != len(set(self.entities))
        ):
            raise ValueError("Invalid scene entities.")

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class CharacterStats:
    health: int = 100
    mana: int = 50
    strength: int = 0
    dexterity: int = 0
    constitution: int = 0
    intelligence: int = 0
    wisdom: int = 0
    charisma: int = 0
    initiative: int = 0
    armour_class: int = 10
    speed: float = 30.0

@dataclass
class PlayerState(CharacterStats):
    user_id: int | None = None
    name: str = ""
    character_class: str = ""
    race: str = ""
    background: str = ""
    alignment: str = ""
    experience: int = 0
    level: int = 1
    inventory: list[str] = field(default_factory=list)
    gold: int = 0
    description: str = ""
    personality: str = ""
    learned_abilities: list[str] = field(default_factory=list)
    max_health_override: int | None = None
    max_mana_override: int | None = None
    image: str = ""
    allow_custom_abilities: bool = False

    def modifier(self, ability: str) -> int:
        if ability not in ABILITIES:
            raise ValueError(f"Unknown ability: {ability}")
        return (getattr(self, ability) - 10) // 2

    @property
    def max_health(self) -> int:
        return self.max_health_override if self.max_health_override is not None else max(1, 100 + 5 * self.modifier("constitution"))

    @property
    def max_mana(self) -> int:
        return self.max_mana_override if self.max_mana_override is not None else max(0, 50 + 5 * self.modifier("intelligence"))

    @property
    def available_ability_choices(self) -> int:
        options = class_options(self.character_class)
        total_options = len(options["skills"]) + len(options["spells"])
        return max(0, min(self.level, total_options) - len(self.learned_abilities))

    def validate(self) -> None:
        if type(self.user_id) is not int or self.user_id <= 0:
            raise ValueError("Invalid player ID.")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 80:
            raise ValueError("Character name must be between 1 and 80 characters.")
        if any(char in self.name for char in "\r\n"):
            raise ValueError("Character names cannot contain line breaks.")
        if self.character_class not in CHARACTER_CLASSES:
            raise ValueError(f"Choose a class: {', '.join(CHARACTER_CLASSES)}.")
        for ability in ABILITIES:
            score = getattr(self, ability)
            if type(score) is not int or not 1 <= score <= 30:
                raise ValueError(f"{ability.title()} must be an integer from 1 to 30.")
        if type(self.initiative) is not int:
            raise ValueError("Initiative must be an integer.")
        if (
            type(self.speed) not in (int, float) or self.speed < 0
            or (type(self.speed) is float and not math.isfinite(self.speed))
        ):
            raise ValueError("Speed must be a nonnegative finite number.")
        if self.max_health_override is not None and (
            type(self.max_health_override) is not int or self.max_health_override < 1
        ):
            raise ValueError("Maximum health must be a positive integer.")
        if self.max_mana_override is not None and (
            type(self.max_mana_override) is not int or self.max_mana_override < 0
        ):
            raise ValueError("Maximum mana must be a nonnegative integer.")
        if any(not isinstance(value, str) for value in (self.race, self.background, self.alignment)):
            raise ValueError("Invalid character details.")
        if len(self.background) > BACKGROUND_MAX_LENGTH:
            raise ValueError(f"Background must be at most {BACKGROUND_MAX_LENGTH} characters.")
        for label, value, limit in (
            ("Description", self.description, DESCRIPTION_MAX_LENGTH),
            ("Personality", self.personality, DETAIL_MAX_LENGTH),
        ):
            if not isinstance(value, str) or len(value) > limit or any(char in value for char in "\r\n"):
                raise ValueError(f"{label} must be at most {limit} characters and contain no line breaks.")
        if self.image:
            validate_image({"description": "character", "data": self.image})
        if type(self.health) is not int or not 0 <= self.health <= self.max_health:
            raise ValueError("Invalid health.")
        if type(self.mana) is not int or not 0 <= self.mana <= self.max_mana:
            raise ValueError("Invalid mana.")
        if any(type(value) is not int or value < 0 for value in (self.experience, self.gold)):
            raise ValueError("Invalid experience or gold.")
        if type(self.level) is not int or self.level < 1:
            raise ValueError("Invalid level.")
        if not isinstance(self.inventory, list) or not all(isinstance(item, str) for item in self.inventory):
            raise ValueError("Invalid inventory.")
        if not isinstance(self.learned_abilities, list) or not all(
            isinstance(ability, str) for ability in self.learned_abilities
        ):
            raise ValueError("Invalid learned abilities.")
        if type(self.allow_custom_abilities) is not bool:
            raise ValueError("Invalid custom ability setting.")
        options = class_options(self.character_class)
        allowed = set(options["skills"] + options["spells"])
        if self.allow_custom_abilities:
            if any(
                ability != ability.strip() or not ability or len(ability) > 100
                or any(char in ability for char in "\r\n")
                for ability in self.learned_abilities
            ):
                raise ValueError("Learned abilities must be nonempty names of at most 100 characters on one line.")
        elif (
            len(self.learned_abilities) > self.level
            or len(self.learned_abilities) != len(set(self.learned_abilities))
            or any(ability not in allowed for ability in self.learned_abilities)
        ):
            raise ValueError("Invalid learned abilities.")

    def award_experience(self, amount: int) -> None:
        if type(amount) is not int or amount <= 0:
            raise ValueError("XP must be a positive integer.")
        self.experience += amount
        earned_level = sum(self.experience >= threshold for threshold in XP_THRESHOLDS)
        self.level = max(self.level, earned_level)


@dataclass
class PendingCheck:
    ability: str
    action: str
    result: str | None = None

    def validate(self) -> None:
        if self.ability not in ABILITIES:
            raise ValueError("Invalid pending check ability.")
        if not isinstance(self.action, str) or not self.action.strip():
            raise ValueError("Invalid pending check action.")
        if self.result is not None and (not isinstance(self.result, str) or not self.result.strip()):
            raise ValueError("Invalid pending check result.")


@dataclass
class EventOverride:
    instructions: str
    bypass_rules: bool = False

    def validate(self) -> None:
        if not isinstance(self.instructions, str) or not self.instructions.strip():
            raise ValueError("Invalid event override instructions.")
        if type(self.bypass_rules) is not bool:
            raise ValueError("Invalid event override rule bypass.")


class GameStateManager:
    def __init__(self) -> None:
        self.campaign_notes = {}
        self.campaign_history = {}
        self.campaign_sessions = {}
        self.campaign_transcripts = {}
        self.current_state = GameState.CHARACTER_CREATION
        self.players: dict[int, PlayerState] = {}
        self.pending_checks: dict[int, PendingCheck] = {}
        self.instructions: list[str] = []
        self.ooc_comments: list[str] = []
        self.event_overrides: list[EventOverride] = []
        self.images: list[dict[str, str]] = []
        self.roll_frequency = RollFrequency.STANDARD
        self.character_exemptions: set[int] = set()
        self.dm_users: set[int] = set()
        self.entities: dict[str, Entity] = {}
        self.scenes: dict[str, Scene] = {}
        self.active_scenes: set[str] = set()
        self.party: set[str] = set()
        self.tracking_enabled = False

    @property
    def player_count(self) -> int:
        return len(self.players)

    def create_player(
        self, user_id: int, name: str, character_class: str, scores: list[int],
        description: str = "", personality: str = "", race: str = "", background: str = "",
    ) -> PlayerState:
        if user_id in self.players:
            raise ValueError("You already have a character in this campaign.")
        if len(scores) != len(ABILITIES):
            raise ValueError("Provide six ability scores.")
        if any(type(score) is not int or not 1 <= score <= 30 for score in scores):
            raise ValueError("Ability scores must be integers from 1 to 30.")
        for label, value, limit in (
            ("Description", description, DESCRIPTION_MAX_LENGTH),
            ("Race", race, DETAIL_MAX_LENGTH),
            ("Background", background, BACKGROUND_MAX_LENGTH),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label} is required.")
            if len(value) > limit or any(char in value for char in "\r\n"):
                raise ValueError(f"{label} must be at most {limit} characters and contain no line breaks.")
        player = PlayerState(
            user_id=user_id, name=name.strip(), character_class=character_class.lower(),
            description=description.strip(), personality=personality.strip(),
            race=race.strip(), background=background.strip(),
        )
        for ability, score in zip(ABILITIES, scores):
            setattr(player, ability, score)
        player.initiative = player.modifier("dexterity")
        player.health = player.max_health
        player.mana = player.max_mana
        player.validate()
        player.inventory = starter_inventory(player.character_class)
        self.players[user_id] = player
        self.character_exemptions.discard(user_id)
        return player

    def get_player(self, user_id: int) -> PlayerState | None:
        return self.players.get(user_id)

    def delete_player(self, user_id: int) -> None:
        if user_id not in self.players:
            raise ValueError("You don't have a character in this campaign.")
        if user_id in self.pending_checks:
            raise ValueError("Resolve your pending check before deleting your character.")
        del self.players[user_id]
        reference = f"player:{user_id}"
        self.party.discard(reference)
        for scene in self.scenes.values():
            if reference in scene.entities:
                scene.entities.remove(reference)

    def start_character_creation(self) -> None:
        self.current_state = GameState.CHARACTER_CREATION

    def end_character_creation(self) -> None:
        if self.current_state != GameState.CHARACTER_CREATION:
            raise ValueError("Character creation has already ended.")
        self.current_state = GameState.PROLOGUE

    def advance_state(self) -> None:
        if self.current_state == GameState.CHARACTER_CREATION:
            raise ValueError("Use !dm creation end to end character creation.")
        if self.current_state == GameState.EPILOGUE:
            raise ValueError("The campaign is already in the epilogue.")
        self.current_state = GameState(self.current_state.value + 1)

    def to_dict(self) -> dict[str, object]:
        return {
            "current_state": self.current_state.name,
            "players": [asdict(player) for player in self.players.values()],
            "pending_checks": {str(user_id): asdict(check) for user_id, check in self.pending_checks.items()},
            "instructions": self.instructions.copy(),
            "ooc_comments": self.ooc_comments.copy(),
            "event_overrides": [asdict(override) for override in self.event_overrides],
            "images": copy.deepcopy(self.images),
            "roll_frequency": self.roll_frequency.value,
            "character_exemptions": sorted(self.character_exemptions),
            "dm_users": sorted(self.dm_users),
            "entities": [asdict(entity) for entity in self.entities.values()],
            "scenes": [scene.to_dict() for scene in self.scenes.values()],
            "active_scenes": sorted(self.active_scenes),
            "party": sorted(self.party),
            "tracking_enabled": self.tracking_enabled,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "GameStateManager":
        if (
            not isinstance(data, dict)
            or not {"current_state", "players"}.issubset(data)
            or not set(data).issubset(
                {
                    "current_state", "players", "pending_checks", "instructions",
                    "roll_frequency", "character_exemptions", "dm_users", "event_overrides", "map_path",
                    "ooc_comments", "images", "entities", "scenes", "active_scenes", "party",
                    "tracking_enabled",
                }
            )
        ):
            raise ValueError("Invalid campaign game state.")
        if not isinstance(data.get("tracking_enabled", False), bool):
            raise ValueError("Invalid tracking mode.")
        state_name = data["current_state"]
        players = data["players"]
        if not isinstance(state_name, str) or state_name not in GameState.__members__:
            raise ValueError("Invalid campaign phase.")
        if not isinstance(players, list):
            raise ValueError("Invalid campaign players.")
        manager = cls()
        manager.tracking_enabled = data.get("tracking_enabled", False)
        manager.current_state = GameState[state_name]
        for values in players:
            fields = set(PlayerState.__dataclass_fields__)
            if (
                not isinstance(values, dict)
                or not (fields - {"description", "personality", "learned_abilities",
                                  "max_health_override", "max_mana_override", "image",
                                  "initiative", "speed", "allow_custom_abilities"}).issubset(values)
                or not set(values).issubset(fields)
            ):
                raise ValueError("Invalid saved character.")
            player = PlayerState(**values)
            if "initiative" not in values and type(player.dexterity) is int:
                player.initiative = player.modifier("dexterity")
            player.validate()
            if player.user_id is None or player.user_id in manager.players:
                raise ValueError("Invalid or duplicate player ID.")
            manager.players[player.user_id] = player
        pending = data.get("pending_checks", {})
        if not isinstance(pending, dict):
            raise ValueError("Invalid pending checks.")
        for user_id, values in pending.items():
            if (
                not isinstance(user_id, str)
                or not user_id.isdecimal()
                or int(user_id) not in manager.players
                or not isinstance(values, dict)
                or set(values) != {"ability", "action", "result"}
            ):
                raise ValueError("Invalid pending check.")
            check = PendingCheck(**values)
            check.validate()
            manager.pending_checks[int(user_id)] = check
        instructions = data.get("instructions", [])
        if not isinstance(instructions, list) or not all(
            isinstance(instruction, str) and instruction.strip() for instruction in instructions
        ):
            raise ValueError("Invalid campaign instructions.")
        manager.instructions = instructions.copy()
        comments = data.get("ooc_comments", [])
        if not isinstance(comments, list) or not all(
            isinstance(comment, str) and comment.strip() for comment in comments
        ):
            raise ValueError("Invalid OOC comments.")
        manager.ooc_comments = comments.copy()
        images = data.get("images", [])
        if not isinstance(images, list) or len(images) > MAX_IMAGES:
            raise ValueError("Invalid campaign images.")
        for image in images:
            validate_image(image)
        manager.images = copy.deepcopy(images)
        overrides = data.get("event_overrides", [])
        if not isinstance(overrides, list):
            raise ValueError("Invalid event overrides.")
        for values in overrides:
            if not isinstance(values, dict) or set(values) != {"instructions", "bypass_rules"}:
                raise ValueError("Invalid event override.")
            override = EventOverride(**values)
            override.validate()
            manager.event_overrides.append(override)
        frequency = data.get("roll_frequency", RollFrequency.STANDARD.value)
        if not isinstance(frequency, str):
            raise ValueError("Invalid campaign roll frequency.")
        try:
            manager.roll_frequency = RollFrequency(frequency)
        except ValueError as exc:
            raise ValueError("Invalid campaign roll frequency.") from exc
        exemptions = data.get("character_exemptions", [])
        if (
            not isinstance(exemptions, list)
            or any(type(user_id) is not int or user_id <= 0 for user_id in exemptions)
            or len(exemptions) != len(set(exemptions))
            or any(user_id in manager.players for user_id in exemptions)
        ):
            raise ValueError("Invalid character exemptions.")
        manager.character_exemptions = set(exemptions)
        dm_users = data.get("dm_users", [])
        if (
            not isinstance(dm_users, list)
            or any(type(user_id) is not int or user_id <= 0 for user_id in dm_users)
            or len(dm_users) != len(set(dm_users))
        ):
            raise ValueError("Invalid DM users.")
        manager.dm_users = set(dm_users)
        entities = data.get("entities", [])
        if not isinstance(entities, list):
            raise ValueError("Invalid campaign entities.")
        for values in entities:
            fields = set(Entity.__dataclass_fields__)
            if (
                not isinstance(values, dict) or not (fields - {"stats"}).issubset(values)
                or not set(values).issubset(fields)
            ):
                raise ValueError("Invalid saved entity.")
            entity = Entity(**values)
            entity.validate()
            key = entity.name.casefold()
            if key in manager.entities:
                raise ValueError("Duplicate entity name.")
            manager.entities[key] = entity
        scenes = data.get("scenes", [])
        if not isinstance(scenes, list):
            raise ValueError("Invalid campaign scenes.")
        for values in scenes:
            if not isinstance(values, dict) or set(values) != set(Scene.__dataclass_fields__):
                raise ValueError("Invalid saved scene.")
            scene = Scene(**values)
            scene.validate()
            key = scene.name.casefold()
            if key in manager.scenes:
                raise ValueError("Duplicate scene name.")
            manager.scenes[key] = scene
        active = data.get("active_scenes", [])
        if (
            not isinstance(active, list) or not all(isinstance(key, str) and key in manager.scenes for key in active)
            or len(active) != len(set(active))
        ):
            raise ValueError("Invalid active scenes.")
        manager.active_scenes = set(active)
        party = data.get("party", [])
        if not isinstance(party, list) or not all(isinstance(ref, str) for ref in party) or len(party) != len(set(party)):
            raise ValueError("Invalid party.")
        valid_references = {f"player:{user_id}" for user_id in manager.players}
        valid_references.update(f"entity:{key}" for key in manager.entities)
        if any(ref not in valid_references for ref in party) or any(
            ref not in valid_references for scene in manager.scenes.values() for ref in scene.entities
        ):
            raise ValueError("Unknown scene or party member.")
        manager.party = set(party)
        return manager
