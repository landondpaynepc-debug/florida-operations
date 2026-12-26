"""Server-local Discord configuration. Only read records written by this bot."""
import asyncio
from contextvars import ContextVar
from copy import deepcopy
import io
import json
import logging
import re
from types import SimpleNamespace

import aiohttp
import discord
from discord import ui
from discord.ext import commands

_active = ContextVar("operations_guild", default=None)
_servers = {}
_locks = {}
ART = {"assistance": "Ticket panel", "opening": "Ticket opening", "transcript": "Transcript",
       "footer": "Bottom strip", "dashboard": "Dashboard", "rules": "Discord rules",
       "verification": "Verification", "notifications": "Notifications", "whitelist": "Whitelist"}
MARK = "Operations settings"
PREFIX = "operations:settings:"


def bind(guild):
    # Each Discord event and modal runs in its own asyncio task.
    _active.set(guild.id if guild else None)


def cfg():
    return _servers.get(_active.get(), _fallback)


def build(guild, data, previous=None):
    s = _factory(guild)
    s.data = data
    for name in ("category", "transcript_channel", "staff", "management", "directive",
                 "verified", "unverified", "welcome", "verify_channel", "pings",
                 "title", "description", "button", "brand", "dashboard_text", "greeting"):
        if name in data:
            setattr(s, name, data[name])
    s.teams = tuple(zip((s.staff, s.management, s.directive), s.team_names))
    for kind, form in data.get("forms", {}).items():
        s.forms[kind] = (form["name"], form["fields"])
        s.slugs[kind] = form["slug"]
    if data.get("forms") and not data.get("description"):
        s.description = "Choose a request type and complete the private form to contact our team."
    if previous:
        s.icons = previous.icons
    for slot, ref in data.get("images", {}).items():
        if ref:
            setattr(s, slot, f"guild:{guild.id}:{slot}")
    if not data.get("images", {}).get("opening"):
        s.opening = s.assistance
    if not data.get("images", {}).get("whitelist"):
        s.whitelist = s.dashboard
    s.options = tuple(item for item in s.options
                      if (item[0] != "group" or s.whitelist_roles) and (item[0] != "notifications" or s.pings))
    return s


def forget(guild_id):
    _servers.pop(guild_id, None)
    _locks.pop(guild_id, None)
    for slot in ART:
        _art.pop(f"guild:{guild_id}:{slot}", None)


def storage(guild):
    marker = f"{MARK} · {guild.me.id} · {guild.id}"
    return next((c for c in guild.text_channels if c.topic == marker), None)


def file_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    raise ValueError("Upload a PNG, JPEG, WebP or GIF image.")


async def load(guild):
    async with _locks.setdefault(guild.id, asyncio.Lock()):
        if guild.id in _servers:
            return
        s = build(guild, {})
        try:
            room = storage(guild)
            if room:
                if room.permissions_for(guild.default_role).view_channel:
                    raise ValueError("Settings channel is public")
                async for msg in room.history(limit=None):
                    if msg.author.id != guild.me.id or msg.webhook_id or msg.content != MARK:
                        continue
                    if not msg.attachments or msg.attachments[0].filename != "settings.json":
                        continue
                    raw = json.loads(await msg.attachments[0].read())
                    if raw["guild"] != guild.id:
                        raise ValueError("Wrong server")
                    s = build(guild, raw)
                    for slot, ref in raw.get("images", {}).items():
                        if not ref:
                            continue
                        try:
                            post = await room.fetch_message(ref)
                            if post.author.id != guild.me.id or not post.attachments:
                                continue
                            image = await post.attachments[0].read()
                            _art[getattr(s, slot)] = (f"{slot}.{file_type(image)}", image)
                        except (discord.HTTPException, ValueError, aiohttp.ClientError, TimeoutError):
                            logging.warning("Missing %s image in %s", slot, guild.id)
                    break
        except (discord.HTTPException, ValueError, KeyError, TypeError, TimeoutError, aiohttp.ClientError) as exc:
            logging.warning("Could not restore server %s (%s)", guild.id, type(exc).__name__)
            s.locked = True
        _servers[guild.id] = s


async def save(guild, data, image=None):
    room = storage(guild)
    if room is None:
        if cfg().data.get("guild"):
            raise ValueError("Restore the operations-config channel before changing settings.")
        room = await guild.create_text_channel("operations-config",
            topic=f"{MARK} · {guild.me.id} · {guild.id}",
            overwrites={
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                       read_message_history=True, attach_files=True)},
            reason="Store bot settings and banners for this server")
    if room.permissions_for(guild.default_role).view_channel:
        raise ValueError("Make operations-config private first.")
    data["guild"] = guild.id
    if image:
        slot, payload = image
        filename = f"{slot}.{file_type(payload)}"
        post = await room.send(file=discord.File(io.BytesIO(payload), filename=filename))
        data.setdefault("images", {})[slot] = post.id
    updated = build(guild, data, cfg())
    blob = json.dumps(data, ensure_ascii=False).encode()
    await room.send(MARK, file=discord.File(io.BytesIO(blob), filename="settings.json"))
    if image:
        _art[getattr(updated, slot)] = (filename, payload)
    _servers[guild.id] = updated


def menu(guild, note=None):
    s = cfg()
    def channel(cid):
        return f"<#{cid}>" if cid else "Not set"
    def role(rid):
        return f"<@&{rid}>" if rid else "Not set"
    names = [label for label, _ in s.forms.values()]
    options = [
        ("tickets", "Ticket routing", "Category, transcripts and three support roles"),
        ("panel", "Ticket panel", "Heading, description and Open button"),
        *((kind, f"Form {n} · {label}", "Button name, channel prefix and up to five questions")
          for n, (kind, (label, _)) in enumerate(s.forms.items(), 1)),
        ("identity", "Server branding", "Community name and dashboard description"),
        ("members", "Welcome and verification", "Channels, Monolith roles and welcome message"),
        ("pings", "Notification roles", "Choose up to six self-service roles"),
        *(("art_" + k, "Banner · " + label, "Upload an image or restore the default")
          for k, label in ART.items() if k != "whitelist" or s.whitelist_roles)
    ]
    select = ui.Select(custom_id=PREFIX + "edit", placeholder="Choose a setting to edit",
                       options=[discord.SelectOption(label=b, value=a, description=c) for a,b,c in options])
    card = ui.Container(
        ui.TextDisplay(f"## Server setup · {discord.utils.escape_markdown(guild.name)}\n"
                       "Only administrators can change these settings. Each save applies to this server."),
        ui.Separator(),
        ui.TextDisplay(f"**Tickets**  {channel(s.category)}\n**Transcripts**  {channel(s.transcript_channel)}\n"
                       + "\n".join(f"**{label}**  {role(rid)}" for rid, label in s.teams)),
        ui.TextDisplay("**Request types**\n" + " · ".join(names)),
        ui.TextDisplay((f"**Member on join**  {role(s.join_role)}\n" if s.join_role else "") +
                       f"**Welcome**  {channel(s.welcome)}\n**Verification**  {channel(s.verify_channel)}\n"
                       f"**Notification roles**  {len(s.pings)}  ·  **Custom banners**  {sum(bool(x) for x in s.data.get('images',{}).values())}"),
        ui.Separator(), ui.ActionRow(select),
        ui.TextDisplay("Run `!ticketpanel`, `!dashboard` or `!verify` in the destination channel to post or refresh a panel.\n"
                       "-# Keep the private operations-config channel and its files. It is created on the first save."))
    if note:
        card.add_item(ui.TextDisplay(note))
    return ui.LayoutView(timeout=None).add_item(card)


class Editor(ui.Modal):
    def __init__(self, guild, actor, section):
        s = cfg()
        kind = section in s.forms
        title = {"tickets":"Ticket routing", "panel":"Ticket panel", "identity":"Server branding",
                 "members":"Welcome and verification", "pings":"Notification roles"}.get(section)
        super().__init__(title=title or ("Edit request form" if kind else ART[section[4:]] + " banner"), timeout=600)
        self.guild_id, self.actor, self.section = guild.id, actor, section
        self.original = s
        self.inputs = {}

        def add(key, title, control, hint=None):
            self.inputs[key] = control
            self.add_item(ui.Label(text=title, component=control, description=hint))

        def text(key, label, value, limit, hint=None, required=True):
            add(key, label, ui.TextInput(default=value or None, required=required, max_length=limit,
                style=discord.TextStyle.paragraph if limit > 100 else discord.TextStyle.short), hint)

        def choose(key, label, channel=None, required=False, count=1):
            value = getattr(s, key)
            ids = value if count > 1 else [value]
            defaults = [discord.Object(id=x) for x in ids if x and
                        (guild.get_channel(x) if channel else guild.get_role(x))]
            opts = dict(required=required, min_values=int(required), max_values=count, default_values=defaults)
            picker = ui.ChannelSelect(channel_types=[channel], **opts) if channel else ui.RoleSelect(**opts)
            add(key, label, picker)

        if section == "tickets":
            choose("category", "Ticket category", discord.ChannelType.category, True)
            choose("transcript_channel", "Private transcript channel", discord.ChannelType.text, True)
            choose("staff", "Staff role", required=True)
            choose("management", s.team_names[1] + " role · optional")
            choose("directive", s.team_names[2] + " role · optional")
        elif section == "panel":
            text("title", "Heading", s.title, 70)
            text("description", "Description", s.description, 450)
            text("button", "Open button label", s.button, 50)
        elif kind:
            label, fields = s.forms[section]
            text("name", "Button and form name", label, 40)
            text("slug", "Channel prefix", s.slugs[section], 35, "Example: report creates report-username.")
            lines = "\n".join(("" if required else "*") + q for q, _, required in fields)
            text("questions", "Questions · one per line", lines, 250,
                 "Use 1–5 questions up to 45 characters each. Start optional questions with *.")
        elif section == "identity":
            text("brand", "Community name", s.brand, 80)
            text("dashboard_text", "Dashboard introduction", s.dashboard_text, 600)
        elif section == "members":
            choose("welcome", "Welcome channel", discord.ChannelType.text)
            choose("verify_channel", "Monolith verification channel", discord.ChannelType.text)
            choose("verified", "Verified role")
            choose("unverified", "Unverified role")
            text("greeting", "Custom welcome · optional", s.greeting, 400,
                 "Use {who}, {server} and {count}. Leave blank for rotating greetings.", False)
        elif section == "pings":
            choose("pings", "Notification roles", count=6)
        else:
            add("image", "Upload a banner", ui.FileUpload(required=False, min_values=0, max_values=1),
                "PNG, JPEG, GIF or WebP up to 3 MB. Submit without a file to restore the default.")

    async def changes(self, guild):
        s = self.original
        data = deepcopy(s.data)
        section = self.section
        if section.startswith("art_"):
            slot = section[4:]
            values = self.inputs["image"].values
            if not values:
                data.setdefault("images", {}).pop(slot, None)
                return data, None
            if values[0].size > 3_000_000:
                raise ValueError("Choose a banner under 3 MB.")
            payload = await values[0].read()
            file_type(payload)
            return data, (slot, payload)
        edits = {}
        for key, control in self.inputs.items():
            if isinstance(control, ui.TextInput):
                value = control.value.strip()
                if control.required and not value:
                    raise ValueError("Required fields cannot be blank.")
                edits[key] = value
            else:
                ids = [obj.id for obj in control.values]
                if control.required and not ids:
                    raise ValueError("Select all required channels and roles.")
                for rid in ids:
                    if isinstance(control, ui.RoleSelect):
                        role = guild.get_role(rid)
                        if not role or role.is_default() or role.managed:
                            raise ValueError("Choose a regular role from this server.")
                        if key in ("pings", "verified", "unverified"):
                            p = role.permissions
                            if (not role.is_assignable() or p.administrator or p.manage_roles or
                                    p.manage_guild or p.ban_members or p.kick_members or p.moderate_members
                                    or p.manage_channels or p.manage_webhooks):
                                raise ValueError("Use non-moderator roles below the bot for verification and notifications.")
                    elif not guild.get_channel(rid):
                        raise ValueError("Select a channel from this server.")
                edits[key] = ids if key == "pings" else next(iter(ids), 0)
        if section in s.forms:
            slug = re.sub("[^a-z0-9]+", "-", edits["slug"].lower()).strip("-")
            if (not slug or any(slug == v for k,v in s.slugs.items() if k != section)
                    or any(edits["name"].casefold() == v[0].casefold() for k,v in s.forms.items() if k != section)):
                raise ValueError("Use a unique form name and a unique channel prefix with letters or numbers.")
            labels = [q.strip() for q in edits["questions"].splitlines() if q.strip()]
            if not 1 <= len(labels) <= 5:
                raise ValueError("Enter 1–5 questions, one per line.")
            fields = [(q.removeprefix("*").strip(), min(512, 1800 // len(labels)), not q.startswith("*")) for q in labels]
            if any(not q or len(q) > 45 for q, _, _ in fields) or not any(f[2] for f in fields):
                raise ValueError("Use 1–45 characters per question and require at least one answer.")
            data.setdefault("forms", {})[section] = dict(name=edits["name"], slug=slug, fields=fields)
        else:
            data.update(edits)
        new = build(guild, data, s)
        if section == "tickets":
            category = guild.get_channel(new.category)
            dest = guild.get_channel(new.transcript_channel)
            if not isinstance(category, discord.CategoryChannel) or not isinstance(dest, discord.TextChannel):
                raise ValueError("Choose a category and a text channel for transcripts.")
            perms = dest.permissions_for(guild.me)
            if (dest.permissions_for(guild.default_role).view_channel or
                    not (perms.view_channel and perms.send_messages and perms.attach_files and perms.embed_links)):
                raise ValueError("Choose a private transcript channel where I can view, send, embed and attach files.")
            if new.directive and not new.management:
                raise ValueError(f"Choose {s.team_names[1]} before adding {s.team_names[2]}.")
            if (new.category, new.teams) != (s.category, s.teams) and any(
                    (c.topic or "").startswith("fsrp:") and c.category_id == s.category for c in guild.text_channels):
                raise ValueError("Close existing tickets before changing their category or support roles.")
        if section == "members" and bool(new.verified) != bool(new.unverified):
            raise ValueError("Choose both verification roles, or clear both.")
        ids = [r for r in (new.staff, new.management, new.directive, new.verified, new.unverified, *new.pings) if r]
        if new.join_role and new.join_role in ids:
            raise ValueError("Keep the automatic member role separate from staff, verification and notification roles.")
        if len(ids) != len(set(ids)) or set(new.pings) & new.protected:
            raise ValueError("Keep staff, verification and notification roles separate. Whitelist roles cannot be self-assigned.")
        if new.transcript_channel in {new.welcome, new.verify_channel} and new.transcript_channel:
            raise ValueError("Keep transcripts separate from welcome and verification channels.")
        return data, None

    async def on_submit(self, i):
        if (i.guild_id != self.guild_id or i.user.id != self.actor or not i.permissions.administrator
                or not i.user.guild_permissions.administrator):
            return await i.response.send_message("Only this server's administrator can save these settings.", ephemeral=True)
        bind(i.guild)
        await i.response.send_message("Saving this server’s settings…", ephemeral=True)
        async with _locks.setdefault(i.guild_id, asyncio.Lock()):
            try:
                if cfg() is not self.original or cfg().locked:
                    raise ValueError("Settings changed or could not be loaded. Reopen !setup before saving.")
                data, image = await self.changes(i.guild)
                await save(i.guild, data, image)
                note = "**Saved for this server.**"
            except ValueError as exc:
                note = f"**Not saved.** {exc}"
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
                logging.warning("Setup save failed in %s (%s)", i.guild_id, type(exc).__name__)
                note = "**Save failed.** Check Manage Channels, Manage Roles, Read Message History, Send Messages and Attach Files."
        await i.edit_original_response(content=None, view=menu(i.guild, note),
                                       allowed_mentions=discord.AllowedMentions.none())


async def handle(i, key):
    if not i.user.guild_permissions.administrator:
        return await i.response.send_message("Only administrators can change server settings.", ephemeral=True)
    if cfg().locked:
        return await i.response.send_message("Check access to operations-config and run !setup again.", ephemeral=True)
    if key == PREFIX + "open":
        return await i.response.send_message(view=menu(i.guild), ephemeral=True)
    section = i.data["values"][0]
    await i.response.send_modal(Editor(i.guild, i.user.id, section))


def register(bot, factory, artwork):
    global _factory, _art, _fallback
    _factory, _art = factory, artwork
    _fallback = build(None, {})

    @bot.command(name="setup")
    @commands.guild_only()
    async def setup_command(ctx):
        if not ctx.author.guild_permissions.administrator:
            return await ctx.send("Only administrators can run !setup.", delete_after=6)
        if cfg().locked:
            _servers.pop(ctx.guild.id, None)
            await load(ctx.guild)
        view = ui.View(timeout=None)
        view.add_item(ui.Button(label="Open setup", style=discord.ButtonStyle.secondary, custom_id=PREFIX + "open"))
        await ctx.send("**Server setup** · Administrators only. Your choices will open privately.",
                       view=view, delete_after=180, nonce=str(ctx.message.id))
