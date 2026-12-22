"""Discord commands for reviewing generated campaign material."""

import discord

from core.message_utils import message_chunks
from core.review_content import add_entry, get_entry, list_entries, review_entry
from src.discord_frontend import bot_context as app


async def handle_review_command(message: discord.Message, text: str, *, deltas: bool) -> bool | None:
    parts = text.split(maxsplit=3)
    action = parts[2].lower() if len(parts) >= 3 else ""
    argument = parts[3].strip() if len(parts) == 4 else ""
    label = "delta" if deltas else "generated"
    usage = (
        "Use `!dm delta add <canon path> | <name> | <change>`, "
        "`!dm delta list [status]`, `!dm delta show <id>`, or "
        "`!dm delta review <id> | approve|reject`."
        if deltas else
        "Use `!dm generated add <npcs|locations|lore> | <name> | <content>`, "
        "`!dm generated list [kind] [status]`, `!dm generated show <kind> | <id>`, or "
        "`!dm generated review <kind> | <id[, id...]|all> | approve|reject`."
    )
    try:
        if action == "add":
            fields = [part.strip() for part in argument.split("|", maxsplit=2)]
            if len(fields) != 3:
                await message.reply(usage)
                return
            if deltas:
                target, name, content = fields
                entry = add_entry(
                    app.DYNAMICCONTENT_DIR, "deltas", name, content,
                    base=app.BASECANON_DIR, target=target,
                )
            else:
                kind, name, content = fields
                kind = kind.lower()
                if kind not in ("npcs", "locations", "lore"):
                    raise ValueError("Choose npcs, locations, or lore.")
                entry = add_entry(app.DYNAMICCONTENT_DIR, kind, name, content)
            await message.reply(
                f"Queued {label} `{entry['id']}` for DM review.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        if action == "list":
            options = argument.lower().split()
            if deltas:
                if len(options) > 1:
                    await message.reply(usage)
                    return
                kinds, status = ("deltas",), options[0] if options else "unreviewed"
            else:
                if len(options) > 2:
                    await message.reply(usage)
                    return
                kinds = (options[0],) if options else ("npcs", "locations", "lore")
                if any(kind not in ("npcs", "locations", "lore") for kind in kinds):
                    raise ValueError("Choose npcs, locations, or lore.")
                status = options[1] if len(options) == 2 else "unreviewed"
            entries = [
                entry for kind in kinds
                for entry in list_entries(app.DYNAMICCONTENT_DIR, kind, status)
            ]
            result = "\n".join(
                f"{entry['kind']} | {entry['id']} | {entry['name']} | {entry['status']}"
                for entry in entries
            ) or f"No {status} {label} entries."
        elif action in ("show", "review"):
            if action == "review" and not deltas and "|" not in argument:
                options = argument.split()
                if len(options) == 3 and options[1].lower() == "approve" and options[2].lower() == "all":
                    argument = f"{options[0]} | all | approve"
            fields = [part.strip() for part in argument.split("|")]
            if deltas:
                fields.insert(0, "deltas")
            if len(fields) != (2 if action == "show" else 3):
                await message.reply(usage)
                return
            kind, entry_id = fields[0].lower(), fields[1]
            if not deltas and kind not in ("npcs", "locations", "lore"):
                raise ValueError("Choose npcs, locations, or lore.")
            if action == "review":
                decision = {"approve": "approved", "reject": "rejected"}.get(fields[2].lower())
                if decision is None:
                    raise ValueError("Choose approve or reject.")
                if not deltas and (entry_id.lower() == "all" or "," in entry_id):
                    if decision != "approved":
                        raise ValueError("Bulk review supports approval only.")
                    if entry_id.lower() == "all":
                        entries = list_entries(app.DYNAMICCONTENT_DIR, kind, "unreviewed")
                    else:
                        ids = [value.strip() for value in entry_id.split(",")]
                        if any(not value for value in ids) or len(set(ids)) != len(ids):
                            raise ValueError("Provide distinct entry IDs separated by commas.")
                        entries = [get_entry(app.DYNAMICCONTENT_DIR, kind, value) for value in ids]
                    completed = 0
                    try:
                        for item in entries:
                            review_entry(
                                app.DYNAMICCONTENT_DIR, kind, item["id"], decision, base=app.BASECANON_DIR,
                            )
                            completed += 1
                    except (ValueError, OSError):
                        app.logger.exception("Could not complete bulk generated-content approval")
                        await message.reply(
                            f"Confirmed {completed} of {len(entries)} approvals before an error; "
                            "other entries may also have changed. Check the bot logs and list their status.",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        return
                    await message.reply(
                        f"Approved {completed} generated {kind} entries.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return True
                entry = review_entry(app.DYNAMICCONTENT_DIR, kind, entry_id, decision, base=app.BASECANON_DIR)
                await message.reply(
                    f"{label.title()} `{entry['id']}` marked {decision}.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return True
            entry = get_entry(app.DYNAMICCONTENT_DIR, kind, entry_id)
            target = f"\nTarget: {entry['target']}" if entry["target"] else ""
            result = (
                f"{entry['kind']} | {entry['id']} | {entry['name']} | {entry['status']}"
                f"{target}\n{entry['content']}"
            )
        else:
            await message.reply(usage)
            return
    except ValueError as exc:
        await message.reply(f"Could not process {label}: {exc}", allowed_mentions=discord.AllowedMentions.none())
        return
    except OSError:
        app.logger.exception("Could not access %s review data", label)
        await message.reply(f"Could not access {label} review data; check the bot logs.")
        return
    chunks = message_chunks(result)
    await message.reply(chunks[0], allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await message.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
