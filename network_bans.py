"""Owner-only moderation across servers currently connected to this bot."""
import asyncio
import logging
import re
from collections import Counter

import discord
from discord.ext import commands


async def apply_ban(guild, target, prefix, reason, undo):
    if guild.unavailable or not guild.me or not guild.me.guild_permissions.ban_members:
        return "missing access"
    if target.id == guild.owner_id:
        return "protected"
    try:
        try:
            entry = await guild.fetch_ban(target)
        except discord.NotFound as exc:
            if exc.code != 10026:  # Unknown Ban
                raise
            entry = None
        if entry and not (entry.reason or "").startswith(prefix):
            return "local ban preserved"
        if undo:
            if not entry:
                return "not banned"
            await guild.unban(target, reason=reason)
            return "unbanned"
        if entry:
            return "already banned"
        member = guild.get_member(target.id)
        if member and member.top_role >= guild.me.top_role:
            return "role hierarchy"
        await guild.ban(target, reason=reason, delete_message_seconds=0)
        return "banned"
    except discord.Forbidden:
        return "permission denied"
    except (discord.HTTPException, OSError, TimeoutError) as exc:
        logging.warning("Network moderation failed in %s (%s)", guild.id, type(exc).__name__)
        return "failed"


def register(bot):
    lock = asyncio.Lock()

    @bot.command(name="globalban", aliases=["unglobalban"])
    @commands.guild_only()
    async def network_ban(ctx, target: str = "", *, reason: str = ""):
        # Application team developers must not inherit the owner's authority.
        try:
            app = await bot.application_info()
        except discord.HTTPException:
            return await ctx.send("Couldn't verify the bot owner. No bans changed.", delete_after=10)
        owner = app.team.owner_id if app.team else app.owner.id
        if ctx.author.id != owner:
            return await ctx.send("Only the bot owner can use this command.", delete_after=6)
        match = re.fullmatch(r"(?:<@!?(\d{17,20})>|(\d{17,20}))", target)
        if not match:
            return await ctx.send(f"Use !{ctx.invoked_with} @member or user_ID followed by an optional reason.", delete_after=12)
        uid = int(match[1] or match[2])
        undo = ctx.invoked_with == "unglobalban"
        if uid in (owner, bot.user.id) or uid >= 2**64:
            return await ctx.send("This account cannot be targeted.", delete_after=8)
        user = discord.Object(id=uid)
        prefix = f"[globalban/{bot.user.id}] "
        audit = (prefix + f"Owner {owner} | " + (reason.strip() or "No reason given"))[:460]
        async with lock:
            guilds = list(bot.guilds)
            results = await asyncio.gather(*(apply_ban(g, user, prefix, audit, undo) for g in guilds))
        summary = " · ".join(f"{count} {name}" for name, count in Counter(results).items())
        for guild, result in zip(guilds, results):
            logging.info("%s guild %s: %s", ctx.invoked_with, guild.id, result)
        await ctx.send(f"**{ctx.invoked_with}** · {uid} · {len(guilds)} servers\n{summary}",
                       allowed_mentions=discord.AllowedMentions.none(), delete_after=30)
