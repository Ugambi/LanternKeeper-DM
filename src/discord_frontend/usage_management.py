"""Private, channel-scoped DM/admin telemetry review surfaces."""

import asyncio
import io
import json
import sqlite3

import discord
from discord import app_commands

from core.audit_redaction import redact
from core.request_tracker import request_scope
from src.discord_frontend import bot_context as app


usage_tree = app_commands.CommandTree(app.client)
usage = app_commands.Group(name="usage", description="Review LLM usage for this play channel")


def can_review(interaction: discord.Interaction) -> bool:
    if interaction.guild is None or interaction.channel_id != app.PLAY_CHANNEL_ID:
        return False
    permissions = getattr(interaction.user, "guild_permissions", None)
    state = app.game_states.get(interaction.channel_id)
    return bool(
        permissions and (permissions.manage_guild or permissions.administrator)
        or state is not None and interaction.user.id in state.dm_users
    )


async def _authorize(interaction):
    if not can_review(interaction):
        await interaction.response.send_message("Only this channel's DMs/admins can review telemetry.", ephemeral=True)
        return False
    await interaction.response.defer(ephemeral=True)
    return True


async def _send(interaction, payload, filename):
    text = json.dumps(redact(payload), indent=2, ensure_ascii=True)
    if len(text) <= 1800:
        await interaction.followup.send(f"```json\n{text}\n```", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.followup.send(
            file=discord.File(io.BytesIO(text.encode("utf-8")), filename=filename),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


@usage.command(name="request", description="Show call counts, routes, tokens, and credits")
async def usage_request(interaction: discord.Interaction, request_id: str | None = None):
    if not await _authorize(interaction):
        return
    async with request_scope(
        app.audit_store, guild_id=interaction.guild_id, channel_id=interaction.channel_id,
        user_id=interaction.user.id, command_name="usage request",
    ):
        try:
            sql = "SELECT * FROM request_summaries WHERE guild_id=? AND channel_id=?"
            parameters = [interaction.guild_id, interaction.channel_id]
            if request_id:
                sql += " AND request_id=?"
                parameters.append(request_id)
            else:
                sql += " AND command_name NOT IN ('usage request','trace')"
            rows = await asyncio.to_thread(
                app.audit_store.query, sql + " ORDER BY started_at_utc DESC LIMIT 1", parameters,
            )
            if not rows:
                await interaction.followup.send("No matching request in this channel.", ephemeral=True)
                return
            result = rows[0]
            for name in ("calls_by_route_json", "calls_by_model_json"):
                result[name] = json.loads(result[name])
            await _send(interaction, result, "usage.json")
        except (OSError, ValueError, sqlite3.Error):
            app.logger.exception("Could not inspect request telemetry")
            await interaction.followup.send("Telemetry could not be read; check app.log.", ephemeral=True)


@usage_tree.command(name="trace", description="Privately inspect a redacted LLM call")
async def trace(interaction: discord.Interaction, trace_id: str):
    if not await _authorize(interaction):
        return
    async with request_scope(
        app.audit_store, guild_id=interaction.guild_id, channel_id=interaction.channel_id,
        user_id=interaction.user.id, command_name="trace",
    ):
        try:
            rows = await asyncio.to_thread(
                app.audit_store.query,
                "SELECT * FROM llm_calls WHERE trace_id=? AND guild_id=? AND channel_id=?",
                (trace_id, interaction.guild_id, interaction.channel_id),
            )
            if not rows:
                await interaction.followup.send("No matching trace in this channel.", ephemeral=True)
                return
            traces = await asyncio.to_thread(app.audit_store.traces, trace_id=trace_id)
            await _send(interaction, traces[0] if traces else rows[0], "trace.json")
        except (OSError, ValueError, sqlite3.Error):
            app.logger.exception("Could not inspect LLM trace")
            await interaction.followup.send("Trace could not be read; check app.log.", ephemeral=True)


usage_tree.add_command(usage)
