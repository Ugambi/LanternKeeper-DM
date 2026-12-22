GENERAL_SKILLS = (
    "Perception", "Insight", "Investigation", "Survival",
    "Persuasion", "Stealth", "First Aid", "Athletics",
)

# These are homebrew choices, not a complete implementation of D&D class rules.
CLASS_OPTIONS = {
    "barbarian": {
        "skills": ("Battle Fury", "Reckless Charge", "Enduring Spirit", "Heavy Swing",
                   "Intimidating Roar", "Primal Instinct", "Danger Sense", "Brutal Grapple",
                   "Unyielding Guard", "Wild Pursuit", "Mountain Resilience", "Savage Leap"),
        "spells": (),
    },
    "bard": {
        "skills": ("Inspiring Performance", "Silver Tongue", "Quick Wit", "Lore Keeper",
                   "Disarming Humor", "Stage Presence"),
        "spells": ("Soothing Melody", "Discordant Note", "Veil of Glamour", "Echoing Voice",
                   "Enchanted Lullaby", "Rallying Refrain"),
    },
    "cleric": {
        "skills": ("Sacred Lore", "Divine Counsel", "Ritual Blessing", "Sanctuary Keeper"),
        "spells": ("Healing Light", "Radiant Ward", "Sacred Flame", "Guiding Light",
                   "Purifying Touch", "Shielding Prayer", "Spirit Beacon", "Restoring Grace"),
    },
    "druid": {
        "skills": ("Nature Lore", "Beast Empathy", "Herbal Remedy", "Wild Tracking"),
        "spells": ("Thorn Grasp", "Healing Bloom", "Moonlit Veil", "Gust of Leaves",
                   "Root Ward", "Animal Whisper", "Rain Call", "Earthen Shield"),
    },
    "fighter": {
        "skills": ("Shield Wall", "Precise Strike", "Defensive Stance", "Tactical Feint",
                   "Weapon Mastery", "Battle Command", "Riposte", "Guarded Advance",
                   "Heavy Blow", "Steady Aim", "Disarming Strike", "Combat Endurance"),
        "spells": (),
    },
    "monk": {
        "skills": ("Focused Strike", "Flowing Defense", "Swift Step", "Inner Calm",
                   "Stunning Palm", "Evasive Roll", "Patient Guard", "Balanced Stance",
                   "Deflecting Motion", "Meditative Recovery", "Leaping Kick", "Precision Blow"),
        "spells": (),
    },
    "paladin": {
        "skills": ("Oathbound Resolve", "Protective Stance", "Sacred Weapon", "Inspiring Courage",
                   "Vigilant Guard", "Righteous Challenge"),
        "spells": ("Radiant Strike", "Healing Touch", "Consecrated Shield", "Beacon of Hope",
                   "Purifying Light", "Guardian Blessing"),
    },
    "ranger": {
        "skills": ("Trail Sense", "Hunter's Marksmanship", "Wilderness Camouflage", "Beast Companion",
                   "Tracking Expertise", "Ambush Tactics", "Swift Pursuit", "Trapcraft"),
        "spells": ("Bramble Snare", "Hawk Sight", "Forest Veil", "Nature's Remedy"),
    },
    "rogue": {
        "skills": ("Sneak Attack", "Lockcraft", "Quick Escape", "Cunning Feint",
                   "Silent Movement", "Trap Detection", "Disguise", "Sleight of Hand",
                   "Ambush", "Evasive Footwork", "Shadow Hide", "Keen Observation"),
        "spells": (),
    },
    "sorcerer": {
        "skills": ("Innate Magic", "Arcane Intuition", "Empowered Casting", "Magical Focus"),
        "spells": ("Flame Burst", "Frost Shard", "Storm Spark", "Arcane Shield",
                   "Blink Step", "Wild Surge", "Force Wave", "Shimmering Veil"),
    },
    "warlock": {
        "skills": ("Pact Lore", "Eldritch Focus", "Otherworldly Bargain", "Forbidden Insight"),
        "spells": ("Eldritch Bolt", "Shadow Veil", "Hexing Mark", "Spectral Grasp",
                   "Pact Ward", "Whispering Darkness", "Soul Lantern", "Nightmare Glimpse"),
    },
    "wizard": {
        "skills": ("Arcane Study", "Runic Research", "Ritual Casting", "Spell Analysis"),
        "spells": ("Arcane Bolt", "Flame Orb", "Frost Shield", "Mystic Barrier",
                   "Illusory Image", "Floating Light", "Force Push", "Teleporting Step"),
    },
}

XP_THRESHOLDS = (
    0, 300, 900, 2700, 6500, 14000, 23000, 34000, 48000, 64000,
    85000, 100000, 120000, 140000, 165000, 195000, 225000, 265000,
    305000, 355000,
)


def class_options(character_class: str) -> dict[str, tuple[str, ...]]:
    options = CLASS_OPTIONS[character_class]
    return {"skills": GENERAL_SKILLS + options["skills"], "spells": options["spells"]}
