def format_inventory(items: list[str]) -> str:
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for item in items:
        key = item.casefold()
        if key not in counts:
            names[key] = item
            counts[key] = 0
        counts[key] += 1
    return ", ".join(
        f"{count}x {names[key]}" if count > 1 else names[key]
        for key, count in counts.items()
    )


def message_chunks(content: str, limit: int = 2000) -> list[str]:
    """Split an LLM response into Discord-sized messages without dropping text."""
    content = content.strip()
    if not content:
        return ["*(The DM has no words for the moment.)*"]

    # Prefer splitting at a line or word boundary; use the limit if neither fits.
    chunks = []
    while len(content) > limit:
        split_at = content.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = content.rfind(" ", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(content[:split_at].rstrip())
        content = content[split_at:].lstrip()
    chunks.append(content)
    return chunks
