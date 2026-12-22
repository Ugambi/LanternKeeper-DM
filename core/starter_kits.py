STARTER_KITS: dict[str, tuple[str, ...]] = {
    "barbarian": (
        "Greataxe", "Handaxe", "Handaxe", "Explorer's Pack", *("Javelin",) * 4,
    ),
    "bard": (
        "Rapier", "Diplomat's Pack", "Lute", "Leather Armor", "Dagger",
    ),
    "cleric": (
        "Mace", "Scale Mail", "Light Crossbow", *("Bolt",) * 20,
        "Priest's Pack", "Shield", "Holy Symbol",
    ),
    "druid": (
        "Wooden Shield", "Scimitar", "Leather Armor", "Explorer's Pack", "Druidic Focus",
    ),
    "fighter": (
        "Chain Mail", "Longsword", "Shield", "Light Crossbow", *("Bolt",) * 20,
        "Dungeoneer's Pack",
    ),
    "monk": (
        "Shortsword", "Dungeoneer's Pack", *("Dart",) * 10,
    ),
    "paladin": (
        "Longsword", "Shield", *("Javelin",) * 5, "Priest's Pack", "Chain Mail", "Holy Symbol",
    ),
    "ranger": (
        "Scale Mail", "Shortsword", "Shortsword", "Dungeoneer's Pack", "Longbow", "Quiver",
        *("Arrow",) * 20,
    ),
    "rogue": (
        "Rapier", "Shortbow", "Quiver", *("Arrow",) * 20, "Burglar's Pack", "Leather Armor",
        "Dagger", "Dagger", "Thieves' Tools",
    ),
    "sorcerer": (
        "Light Crossbow", *("Bolt",) * 20, "Component Pouch", "Dungeoneer's Pack",
        "Dagger", "Dagger",
    ),
    "warlock": (
        "Light Crossbow", *("Bolt",) * 20, "Component Pouch", "Scholar's Pack",
        "Leather Armor", "Club", "Dagger", "Dagger",
    ),
    "wizard": ("Quarterstaff", "Component Pouch", "Scholar's Pack", "Spellbook"),
}


def starter_inventory(character_class: str) -> list[str]:
    return list(STARTER_KITS[character_class])
