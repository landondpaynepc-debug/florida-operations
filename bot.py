import html
from urllib.parse import urlsplit, unquote
import re
import signal
import io
import asyncio
import logging
import os
from collections import deque
from datetime import datetime, timezone
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands, tasks
from types import SimpleNamespace
import network_bans
import server_setup
import staff_applications
from server_setup import bind, cfg

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", chunk_guild_at_startup=False, intents=intents, help_command=None,
                   allowed_mentions=discord.AllowedMentions.none())
STAFF_ID = 1584366487324336138
CATEGORY_ID = 1584353446163648602
TEAMS = (
    (STAFF_ID, "Staff"),
    (1584379891183263806, "Management"),
    (1584379273496760360, "Directive Team"),
)
route_lock = asyncio.Lock()
pending = set()
color = 0xAC7951

async def get(session, url, **params):
    async with session.get("https://" + url, params=params) as r:
        r.raise_for_status()
        return await r.json()

async def account_details(user):
    uid = user["id"]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        extra = await asyncio.gather(
            get(s,"thumbnails.roblox.com/v1/users/avatar-headshot",
                userIds=uid,size="150x150",format="Png"),
            *(get(s,f"friends.roblox.com/v1/users/{uid}/{key}/count")
              for key in ("friends","followers","followings")), return_exceptions=True)
        return user, extra

def clean(value):
    return discord.utils.escape_markdown(value.strip())[:1024] or "None provided"

def profile(name, result):
    if not result:
        return discord.ui.TextDisplay("**Roblox**  No confirmed Monolith profile available")
    user, extra = result
    uid = user["id"]
    if not user.get("created"):
        return discord.ui.TextDisplay(
            f"**Roblox**  [@{clean(user['name'])}](https://www.roblox.com/users/{uid}/profile)\n"
            f"ID \u0060{uid}\u0060\n-# Account linked through Monolith. Roblox profile details are unavailable.")
    joined = int(datetime.fromisoformat(user["created"].replace("Z","+00:00")).timestamp())
    stats = "   ".join(f"{label} **{data['count']:,}**" for label, data in
        zip(("Friends","Followers","Following"), extra[1:]) if isinstance(data,dict) and "count" in data)
    link = f"[{clean(user['displayName'])} (@{clean(user['name'])})](https://www.roblox.com/users/{uid}/profile)"
    text = f"**Roblox**  {link}\nID \u0060{uid}\u0060   \u00b7   Joined <t:{joined}:D>\n{stats}"
    if user.get("isBanned"):
        text += "\n**Account banned**"
    if user.get("description"):
        text += "\n-# " + clean(user["description"]).replace("\n"," ")[:300]
    text += "\n-# Account linked through Monolith"
    if isinstance(extra[0],dict) and extra[0].get("data"):
        url = extra[0]["data"][0].get("imageUrl")
        if url:
            return discord.ui.Section(text, accessory=discord.ui.Thumbnail(url))
    return discord.ui.TextDisplay(text)


def ticket_view(ch, member, role, name, result, title, answers, banner):
    ui = discord.ui
    number = str(ch.id)[-6:]
    opened = int(ch.created_at.timestamp())
    key = f"{role.id}:{member.id}"
    fence = "\u0060" * 3
    def answer(label, value):
        value = value.strip().replace("\u0060", "\u02cb")
        return ui.TextDisplay(f"**{label}**\n{fence}\n{value}\n{fence}")
    card = ui.Container(
        gallery(banner),
        ui.TextDisplay(f"{ticket_heading(title, 'ticket')} \u00b7 #{number}\nThank you for reaching out. A staff member will review your request shortly."),
        ui.Separator(),
        ui.TextDisplay(f"**Opened by**  {member.mention}  \u00b7  \u0060{member.id}\u0060\n**Opened**  <t:{opened}:R>\n**Staff**  {role.mention}"),
        ui.Separator(),
    )
    for label, value in answers:
        if value.strip():
            card.add_item(answer(label, value))
    card.add_item(ui.Separator())
    card.add_item(profile(name, result))
    card.add_item(ui.TextDisplay("-# When this ticket closes, staff save a transcript and the bot sends you a copy by DM."))
    card.add_item(ui.ActionRow(
        ui.Button(label="Claim",emoji=cfg().icons.get("claim"),style=discord.ButtonStyle.secondary,custom_id="fsrp:claim:"+key),
        ui.Button(label="Close",emoji=cfg().icons.get("close"),style=discord.ButtonStyle.secondary,custom_id="fsrp:close:"+key)))
    card.add_item(footer())
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


async def status_update(i, text):
    # The initial response is already visible. Never issue a second follow-up
    # or repeat a completed ticket action if Discord throttles an edit.
    try:
        await i.edit_original_response(content=text, allowed_mentions=discord.AllowedMentions.none())
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
        logging.warning("Status edit unavailable for %s: %s", i.id, getattr(exc, "status", type(exc).__name__))
        return False
    return True


claim_lock = asyncio.Lock()


async def claim(i):
    await i.response.send_message("Claim requested. The ticket card shows the assigned staff member.", ephemeral=True)
    async with claim_lock:
        message = await i.channel.fetch_message(i.message.id)
        view = discord.ui.LayoutView.from_message(message, timeout=None)
        control = next((item for item in view.walk_children()
                        if getattr(item,"custom_id",None) == i.data["custom_id"]), None)
        if not control or control.disabled:
            return await status_update(i, "A staff member already claimed this ticket.")
        control.disabled = True
        control.label = "Claimed"
        header = view.children[0].children[1]
        header.content = header.content.split("\n")[0] + f"\n**Claimed by**  {i.user.mention}"
        await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        await status_update(i, "You claimed this ticket.")


TRANSCRIPT_CHANNEL = 1537425707049685006
TRANSCRIPT_TOP = "https://media.discordapp.net/attachments/1584354612591337492/1586079388225511614/Sessions_copy_8.png?ex=6b2fff0a&is=6b2ead8a&hm=dd36db66e8ac42b91176ebc4c6396a5d340a6e0d9c35dac42dc6b97af8da5636&format=webp&quality=lossless&width=512&height=153"
FOOTER = "https://images-ext-1.discordapp.net/external/z-kvM2WfqGjSBjl1HwwupSvsFGIG-0jJ-01Yy7WjdPk/https/config.monolithtech.cc/api/public/banners/c089d21450dc4174/cd8fd37f084040359570b5e1395911738046b1aaa6514b02eddceff248bf4c6e.png?format=webp&quality=lossless&width=2048&height=103"
artwork = {}
closing = set()


async def load_artwork(label, url):
    if url in artwork:
        return
    origin = "https://" + url.split("/https/", 1)[1].split("?")[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        for source in (url, origin):
            try:
                async with session.get(source) as r:
                    if r.status == 200 and r.content_type in ("image/webp", "image/png", "image/jpeg"):
                        data = await r.read()
                        ext = r.content_type.split("/")[-1]
                        if data and len(data) < 8_000_000:
                            artwork[url] = (f"{label}.{ext}", data)
                            logging.info("Loaded %s artwork (%d bytes)", label, len(data))
                            return
            except (aiohttp.ClientError, TimeoutError):
                continue
    logging.warning("Using remote URL for %s artwork", label)


def art_url(source):
    if not source or (source.startswith("guild:") and source not in artwork):
        return None
    return "attachment://" + artwork[source][0] if source in artwork else source


def art_files(*sources):
    return [discord.File(io.BytesIO(artwork[s][1]), filename=artwork[s][0])
            for s in sources if s in artwork]


def gallery(url):
    if url:
        return discord.ui.MediaGallery().add_item(media=url)
    return discord.ui.Separator(visible=False)



def footer():
    return gallery(art_url(cfg().footer))


def decorated_notice(text):
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(text), footer()))
    return view


def component_text(parts):
    for part in parts:
        if part.get("type") == 10:
            yield part["content"]
        yield from component_text(part.get("components", []))


def message_body(message):
    lines = [message.content] if message.content else []
    lines.extend(component_text([item.to_dict() for item in message.components]))
    for embed in message.embeds:
        lines.extend(t for t in (embed.title, embed.description) if t)
        lines.extend(f"{field.name}: {field.value}" for field in embed.fields)
    lines.extend(f"Sticker: {s.name}" for s in message.stickers)
    if message.reference and message.reference.message_id:
        lines.insert(0, f"Reply to message {message.reference.message_id}")
    return "\n".join(lines)


def claimed_by(message):
    if message.author.id != bot.user.id:
        return None
    for item in message.components:
        parts = item.to_dict().get("components", [])
        if len(parts) > 1:
            match = re.search(r"\n\*\*Claimed by\*\*\s+<@!?(\d+)>", parts[1].get("content", ""))
            if match:
                return match.group(1)
    return None


def stamp(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def html_message(msg):
    body = html.escape(message_body(msg))
    author = html.escape(f"{msg.author.display_name} (@{msg.author.name})")
    files = []
    for a in msg.attachments:
        if msg.author.id == bot.user.id and a.filename.startswith(("florida-assistance.", "ticket-footer.")):
            continue
        label = html.escape(a.filename)
        if a.url.startswith("https://"):
            label = f'<a rel="noreferrer" href="{html.escape(a.url, quote=True)}">{label}</a>'
        files.append(f"<div>Attachment: {label} ({a.size:,} bytes)</div>")
    edited = f" · edited {stamp(msg.edited_at)}" if msg.edited_at else ""
    return (f'<article id="m{msg.id}"><b>{author}</b> <small>{msg.author.id} · '
            f'{stamp(msg.created_at)}{edited}</small><p>{body}</p>{"".join(files)}</article>')


def html_log(channel, title, info, entries):
    rows = "".join(f"<dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd>" for k, v in info)
    return ("""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>""" + html.escape(title) + """</title><style>
body{background:#101114;color:#eee;font:15px/1.55 system-ui;margin:0 auto;padding:4vw;max-width:850px;overflow-wrap:anywhere}
header{background:linear-gradient(130deg,#423025,#201c1b);padding:24px;border-radius:16px;border:1px solid #584534}
h1{font-size:1.6rem;margin:6px 0 14px}small,dt,footer{color:#bfbcc0;font-size:13px}b,a{color:#f0c498}
dl{display:grid;grid-template-columns:100px 1fr;gap:6px}dd{margin:0}p,dd{white-space:pre-wrap}
article{padding:18px 4px;border-bottom:1px solid #343539}p{margin:6px 0}footer{padding:20px 0}
</style><header><small>""" + html.escape(cfg().brand) + """ &nbsp; / &nbsp; TRANSCRIPT</small><h1>"""
            + html.escape(title) + "</h1><div>#" + html.escape(channel.name) + f" · {channel.id}</div><dl>"
            + rows + "</dl></header><main>" + "".join(entries)
            + "</main><footer>Discord attachment links may expire. Message times are in UTC.</footer></html>").encode("utf-8")


def transcript_view(title, owner, claimed, closer, opened, closed, count, reason, filename):
    ui = discord.ui
    claim_label = f"<@{claimed}>" if claimed else "Not claimed"
    summary = (f"**Opened by**  <@{owner}>\n**Claimed by**  {claim_label}\n**Closed by**  <@{closer}>\n"
               f"**Opened**  <t:{int(opened.timestamp())}:F>\n**Closed**  <t:{int(closed.timestamp())}:F>\n"
               f"**Messages**  {count:,}")
    card = ui.Container(
        gallery(art_url(cfg().transcript)),
        ui.TextDisplay(ticket_heading(title, "transcript")),
        ui.TextDisplay(summary),
        ui.Separator(),
        ui.TextDisplay(f"**Reason**  {clean(reason)}\n-# Download the transcript and open it in a browser."),
        ui.File("attachment://" + filename),
        footer(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


def log_channel(guild):
    channel = guild.get_channel(cfg().transcript_channel)
    if not isinstance(channel, discord.TextChannel):
        return None
    if (cfg().primary or cfg().data.get("transcript_channel")) and channel.permissions_for(guild.default_role).view_channel:
        return None
    perms = channel.permissions_for(guild.me)
    if not (perms.view_channel and perms.send_messages and perms.attach_files and perms.embed_links):
        return None
    return channel


def file_components(message):
    for component in message.components:
        if isinstance(component, discord.FileComponent):
            yield component
        for item in getattr(component, "children", ()):
            if isinstance(item, discord.FileComponent):
                yield item


def has_transcript(message, filename, size):
    if any(a.filename == filename and a.size == size for a in message.attachments):
        return True
    # Components V2 returns files inside the container, often with attachments=[].
    for item in file_components(message):
        url = urlsplit(item.media.url)
        name = item.name or unquote(url.path.rsplit("/", 1)[-1]) or url.netloc
        if name != filename or item.size not in (None, size):
            continue
        if item.media.attachment_id or url.scheme == "https" or item.size == size:
            return True
    return False


async def deliver_copy(i, owner, destination, receipt, filename, data, view):
    # Never use the moderator's interaction user or the Roblox input as the recipient.
    try:
        user = bot.get_user(int(owner)) or await bot.fetch_user(int(owner))
        files = art_files(cfg().transcript, cfg().footer)
        files.append(discord.File(io.BytesIO(data), filename=filename))
        sent = await user.send(view=view, files=files, nonce=f"dm-{i.id}",
                               allowed_mentions=discord.AllowedMentions.none())
        if not has_transcript(sent, filename, len(data)):
            raise RuntimeError("Unconfirmed DM attachment")
        if cfg().primary:
            log_transcript_art(sent, filename, len(data), "DM")
        logging.info("Ticket transcript delivered for channel %s", i.channel_id)
        return
    except Exception as exc:
        logging.warning("Transcript DM unconfirmed for channel %s: %s", i.channel_id,
                        getattr(exc, "code", type(exc).__name__))
        note = ("The requester cannot receive DMs." if isinstance(exc, discord.Forbidden)
                else "I couldn't confirm DM delivery.")
    try:
        await destination.send(f"**{filename}** \u00b7 {note} The staff copy is saved above.",
                               reference=receipt.to_reference(fail_if_not_exists=False),
                               allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        logging.warning("Unable to post transcript DM notice: %s", exc.status)


async def save_ticket(i, channel, state, destination, reason):
    if cfg().primary and (cfg().transcript not in artwork or cfg().footer not in artwork):
        await load_main_artwork(i.guild)
    owner, level, _ = state
    number = str(channel.id)[-6:]
    kind = next((key for key, slug in cfg().slugs.items() if channel.name.startswith(slug + "-")), channel.name.split("-ticket-")[0])
    title = f"Ticket #{number} \u00b7 {cfg().forms[kind][0] if kind in cfg().forms else 'Assistance'}"
    if level:
        title += f" / {cfg().teams[level][1]}"
    entries, claimed = [], None
    last_id = None
    async for msg in channel.history(limit=None, oldest_first=True):
        claimed = claimed or claimed_by(msg)
        entries.append(html_message(msg))
        last_id = msg.id
    if not entries:
        raise RuntimeError("Empty ticket history")
    now = discord.utils.utcnow()
    def identity(uid):
        member = i.guild.get_member(int(uid))
        return f"{member} ({uid})" if member else str(uid)
    info = [("Opened by", identity(owner)), ("Claimed by", identity(claimed) if claimed else "Not claimed"),
            ("Closed by", f"{i.user} ({i.user.id})"), ("Opened", stamp(channel.created_at)),
            ("Closed", stamp(now)), ("Messages", len(entries)), ("Reason", reason)]
    data = html_log(channel, title, info, entries)
    if len(data) > destination.guild.filesize_limit:
        raise ValueError("Transcript exceeds Discord upload limit")
    filename = f"ticket-{number}.html"
    view = transcript_view(title, owner, claimed, i.user.id, channel.created_at, now, len(entries), reason, filename)
    files = art_files(cfg().transcript, cfg().footer)
    files.append(discord.File(io.BytesIO(data), filename=filename))
    receipt = await destination.send(view=view, files=files, allowed_mentions=discord.AllowedMentions.none(),
                                     nonce=str(i.id))
    if not has_transcript(receipt, filename, len(data)):
        receipt = await destination.fetch_message(receipt.id)
        if not has_transcript(receipt, filename, len(data)):
            raise RuntimeError("Discord did not confirm the HTML attachment")
    if cfg().primary:
        log_transcript_art(receipt, filename, len(data), "staff")
    return last_id, receipt, filename, data, view


class CloseTicket(discord.ui.Modal, title="Save Transcript & Delete Ticket"):
    reason = discord.ui.TextInput(label="Reason for closing", placeholder="Describe how the request was resolved.",
                                  style=discord.TextStyle.paragraph, max_length=500, required=False)

    def __init__(self, channel_id, owner):
        super().__init__(timeout=300)
        self.channel_id, self.owner = channel_id, owner

    async def on_submit(self, i):
        bind(i.guild)
        if i.channel_id != self.channel_id or not is_staff(i.user):
            return await i.response.send_message("Only staff can close this ticket.", ephemeral=True)
        if i.channel_id in closing:
            return await i.response.send_message("This ticket is already being archived.", ephemeral=True)
        closing.add(i.channel_id)
        try:
            await i.response.send_message(
                "Close requested. The channel will be deleted only after the transcript is saved.",
                ephemeral=True)
            await self.finish(i)
        finally:
            closing.discard(i.channel_id)

    async def finish(self, i):
        async def reply(text):
            if not await status_update(i, text):
                await i.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        destination = log_channel(i.guild)
        if not destination or destination.id == i.channel_id:
            return await reply("Ticket kept open. Check the transcript channel and my View Channel, Send Messages, Attach Files and Embed Links permissions.")
        try:
            channel = await i.guild.fetch_channel(i.channel_id)
            state = ticket_state(channel)
            if not state or state[0] != self.owner or channel.category_id != cfg().category:
                return await reply("This ticket is no longer active.")
            perms = channel.permissions_for(i.guild.me)
            if not perms.read_message_history or not perms.manage_channels:
                return await reply("Ticket kept open. I need Read Message History and Manage Channels.")
            last, receipt, filename, data, view = await save_ticket(i, channel, state, destination, self.reason.value.strip() or "No reason provided")
        except Exception:
            logging.exception("Transcript not confirmed for %s", i.channel_id)
            return await reply("I couldn't confirm the transcript upload. The ticket is still open. Check the log channel before retrying.")
        try:
            async for msg in channel.history(after=discord.Object(id=last), limit=1):
                return await reply("A new message arrived during archiving. The ticket is still open. Close again to include it.")
            await channel.delete(reason=f"Transcript saved. Closed by {i.user.id}")
        except discord.HTTPException:
            return await reply("Transcript saved, but deletion failed. Check Manage Channels.")
        await deliver_copy(i, state[0], destination, receipt, filename, data, view)


@bot.event
async def on_message(message):
    bind(message.guild)
    if (not message.guild and isinstance(message.channel, discord.DMChannel)
            and not message.author.bot and message.content.strip().casefold() == "apply"):
        try:
            await applications.begin(message)
        except (discord.HTTPException, TimeoutError) as exc:
            logging.warning("Staff application DM failed (%s)", type(exc).__name__)
            await message.channel.send("I couldn't open your application. Please send `apply` again.")
        return
    if main_server(message.guild) and message.channel.id == MAIN_VERIFICATION:
        # Discord also sends deferred replies and follow-ups without a command name.
        # Leave the trusted verification app's responses intact in those cases.
        if message.author.id == message.guild.me.id and not message.webhook_id:
            return
        if message.author.id == MONOLITH_APP_ID or message.application_id == MONOLITH_APP_ID:
            if is_monolith_panel(message):
                official_panels[message.guild.id] = message.jump_url
                return
            command = getattr(getattr(message, "interaction", None), "name", None)
            if command in (None, "verify"):
                return
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            logging.warning("Verification channel cleanup failed (Discord %s)", exc.code)
        return
    if (message.guild and not bot.intents.members and message.type == discord.MessageType.new_member
            and isinstance(message.author, discord.Member)):
        return await welcome_member(message.author)
    if message.author.bot or not message.guild:
        return
    ctx = await bot.get_context(message)
    if not ctx.valid:
        return
    await server_setup.load(message.guild)
    try:
        await message.delete()
    except discord.NotFound:
        # A second worker may already have consumed this command during a deploy.
        return
    except discord.HTTPException as exc:
        logging.warning("Command deletion failed in channel %s (HTTP %s)", message.channel.id, exc.status)
    await bot.invoke(ctx)


def ping_only(role):
    return discord.AllowedMentions(everyone=False, users=False, roles=[role], replied_user=False)


async def check_ping(channel, role):
    if not role.mentionable and not channel.permissions_for(channel.guild.me).mention_everyone:
        logging.warning("Missing role mention permission in %s for %s", channel.id, role.id)
        try:
            await channel.send(f"I couldn't notify **{role.name}**. An admin needs to allow me to mention this role.",
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logging.warning("Could not send role permission notice in %s", channel.id)


def is_staff(member):
    return member.guild_permissions.administrator or any(member.get_role(rid) for rid, _ in cfg().teams)


roleall_running = set()


def resolve_bulk_role(guild, value):
    value = value.strip()
    if not value:
        raise ValueError("Use `!roleall @Role`, a role ID, or the full role name.")
    match = re.fullmatch(r"(?:<@&(\d+)>|(\d{15,20}))", value)
    if match:
        role = guild.get_role(int(match[1] or match[2]))
    else:
        name = value.removeprefix("@").casefold()
        matches = [r for r in guild.roles if r.name.casefold() == name]
        if len(matches) > 1:
            raise ValueError("Several roles share that name. Mention the exact role or use its ID.")
        role = matches[0] if matches else None
    if not role:
        raise ValueError("I couldn't find that role in this server. Try a role mention or ID.")
    return role


def check_bulk_role(guild, actor, role):
    if not actor.guild_permissions.administrator:
        raise ValueError("Only server administrators can use `!roleall`.")
    if not role or role.is_default() or role.managed:
        raise ValueError("Choose a regular server role. Discord manages @everyone and integration roles.")
    if actor.id != guild.owner_id and actor.top_role <= role:
        raise ValueError("Choose a role below your highest role.")
    if not guild.me.guild_permissions.manage_roles or not role.is_assignable():
        raise ValueError("I need Manage Roles and a position above the selected role.")
    if not bot.intents.members:
        raise ValueError("Enable Server Members Intent so I can retrieve the full member list.")
    if "verifylock" in cfg().data and role.id == cfg().verified:
        raise ValueError("Verification lock is on. The Verified role requires individual verification.")


async def assign_server_role(guild, actor_id, role_id, permissions, message):
    added = skipped = failed = 0
    last_update = asyncio.get_running_loop().time()
    reason = f"!roleall confirmed by administrator {actor_id}"

    def summary():
        return f"**{added:,}** added · **{skipped:,}** already had it · **{failed:,}** failed"

    async def report(status):
        try:
            await message.edit(content=f"**{status}** · <@&{role_id}>\n{summary()}", view=None,
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logging.warning("Could not update roleall progress in %s", guild.id)

    try:
        # Discord paginates this endpoint. Never rely on the gateway's partial member cache.
        actor = await guild.fetch_member(actor_id)
        async for member in guild.fetch_members(limit=None):
            role = guild.get_role(role_id)
            processed = added + skipped + failed
            if processed and processed % 100 == 0:
                actor = await guild.fetch_member(actor_id)
            check_bulk_role(guild, actor, role)
            if role.permissions.value != permissions:
                raise ValueError("Role permissions changed. Review them before running the command again.")
            if member.get_role(role_id):
                skipped += 1
            else:
                try:
                    await member.add_roles(role, atomic=True, reason=reason)
                    added += 1
                except (discord.HTTPException, OSError, TimeoutError):
                    failed += 1
            now = asyncio.get_running_loop().time()
            if now - last_update >= 20:
                await report("Assigning role")
                last_update = now
    except ValueError as exc:
        return await report(f"Stopped. {exc}")
    except (discord.DiscordException, OSError, TimeoutError) as exc:
        logging.warning("Roleall interrupted in %s (%s)", guild.id, type(exc).__name__)
        return await report("Stopped. Couldn't read the full member list. Run the command again to resume.")
    await report("Role assignment finished" if not failed else "Finished with errors. Check role permissions and retry.")
    logging.info("Roleall guild=%s role=%s actor=%s added=%d skipped=%d failed=%d",
                 guild.id, role_id, actor_id, added, skipped, failed)


class RoleAllConfirmation(discord.ui.View):
    def __init__(self, ctx, role):
        super().__init__(timeout=90)
        self.guild_id = ctx.guild.id
        self.actor_id = ctx.author.id
        self.role_id = role.id
        self.permissions = role.permissions.value
        self.message = None

    async def interaction_check(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.id != self.actor_id:
            await interaction.response.send_message("Only the administrator who requested this can respond.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="Role assignment expired. No roles were changed.", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Assign to Everyone", style=discord.ButtonStyle.secondary)
    async def confirm(self, interaction, button):
        if self.is_finished():
            return
        self.stop()
        guild = interaction.guild
        bind(guild)
        if guild.id in roleall_running:
            return await interaction.response.edit_message(content="Another role assignment is in progress.", view=None)
        roleall_running.add(guild.id)
        try:
            await interaction.response.edit_message(content="Assigning the role to everyone, including bots…", view=None)
            await assign_server_role(guild, self.actor_id, self.role_id, self.permissions, interaction.message)
        finally:
            roleall_running.discard(guild.id)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        if not self.is_finished():
            self.stop()
            await interaction.response.edit_message(content="Cancelled. No roles were changed.", view=None)


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def roleall(ctx, *, role: str = ""):
    if ctx.guild.id in roleall_running:
        return await ctx.send("A role assignment is already running in this server.", delete_after=10)
    try:
        target = resolve_bulk_role(ctx.guild, role)
        check_bulk_role(ctx.guild, ctx.author, target)
    except ValueError as exc:
        return await ctx.send(str(exc), delete_after=15, allowed_mentions=discord.AllowedMentions.none())
    view = RoleAllConfirmation(ctx, target)
    count = ctx.guild.member_count
    audience = f"all **{count:,} members**" if count else "**everyone**"
    warning = ""
    if target.id == cfg().unverified and "verifylock" in cfg().data:
        warning = "\n**This will hide locked channels from everyone who receives Unverified.**"
    elif (target.id in cfg().protected - {cfg().join_role} or target.id == cfg().verified
          or target.id in {rid for rid, _ in cfg().teams}
          or any(getattr(target.permissions, name) for name in
                 ("administrator", "manage_guild", "manage_roles", "manage_channels",
                  "manage_messages", "ban_members", "kick_members", "moderate_members"))):
        warning = "\n**This role can grant elevated permissions or restricted access to everyone.**"
    view.message = await ctx.send(
        f"Assign {target.mention} to {audience} in this server, including bots?{warning}\n"
        "Members who already have it will be skipped. This confirmation expires in 90 seconds.",
        view=view, nonce=str(ctx.message.id), allowed_mentions=discord.AllowedMentions.none())


@roleall.error
async def roleall_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("Only server administrators can use `!roleall`.", delete_after=8)
    logging.error("Roleall failed (%s)", type(getattr(error, "original", error)).__name__)
    await ctx.send("Could not start role assignment. Check my channel and role permissions.", delete_after=12)


@bot.command()
@commands.guild_only()
async def say(ctx, *, message: str = ""):
    if not is_staff(ctx.author):
        return await ctx.send("Only staff can use !say.", delete_after=6)
    message = message.strip()
    if not message or len(message) > 2000:
        return await ctx.send("Use !say followed by a message of up to 2,000 characters.", delete_after=8)
    await ctx.send(message, allowed_mentions=discord.AllowedMentions.none(), nonce=str(ctx.message.id))


def ticket_state(channel):
    # Original tickets have only the first three fields and start at Staff.
    parts = (getattr(channel, "topic", None) or "").split(":")
    if (len(parts) not in (3, 5) or parts[0] != "fsrp" or not parts[1].isdigit()
            or parts[2] != str(cfg().staff)):
        return None
    if len(parts) == 3:
        return parts[1], 0, 0
    if parts[3] not in ("0", "1", "2") or not parts[4].isdigit():
        return None
    return parts[1], int(parts[3]), int(parts[4])


@bot.command()
@commands.guild_only()
async def adduser(ctx, *, user: str = ""):
    if not is_staff(ctx.author):
        return await ctx.send("Only staff can add members to a ticket.", delete_after=8)
    if (not cfg().category or not isinstance(ctx.channel, discord.TextChannel)
            or ctx.channel.category_id != cfg().category or not ticket_state(ctx.channel)):
        return await ctx.send("Use `!adduser` inside an active ticket.", delete_after=8)
    match = re.fullmatch(r"(?:<@!?([0-9]{17,20})>|([0-9]{17,20}))", user.strip())
    if not match or not 0 < (uid := int(match[1] or match[2])) < 2**64:
        return await ctx.send("Use `!adduser @member` or `!adduser <user ID>`.", delete_after=10)
    try:
        member = await ctx.guild.fetch_member(uid)
    except discord.NotFound:
        return await ctx.send("That member isn't in this server.", delete_after=8)
    except discord.HTTPException:
        return await ctx.send("I couldn't look up that member. Please try again.", delete_after=8)
    if member.bot:
        return await ctx.send("Choose a server member instead of a bot.", delete_after=8)

    # Routing replaces the channel's overwrite list. Serialize with it so a
    # simultaneous escalation cannot undo a new participant's access.
    async with route_lock:
        try:
            channel = await ctx.guild.fetch_channel(ctx.channel.id)
            state = ticket_state(channel)
            if not state or channel.category_id != cfg().category or channel.id in closing:
                return await ctx.send("This ticket is no longer open.", delete_after=8)
            if state[0] == str(member.id) or channel.permissions_for(member).view_channel:
                return await ctx.send("That member already has access to this ticket.", delete_after=8)
            access = channel.overwrites_for(member)
            access.update(view_channel=True, read_message_history=True, send_messages=True, attach_files=True)
            await channel.set_permissions(member, overwrite=access, reason=f"Ticket participant added by {ctx.author.id}")
        except discord.Forbidden:
            return await ctx.send("I need Manage Roles in this ticket to add a member.", delete_after=10)
        except discord.HTTPException as exc:
            logging.warning("Ticket participant update failed in %s (Discord %s)", ctx.channel.id, exc.code)
            return await ctx.send("I couldn't update this ticket's permissions. Please try again.", delete_after=10)

    notice = f"**Member added**  ·  {member.mention}\n-# Added by {ctx.author.mention} with access to the full ticket history."
    await ctx.send(view=decorated_notice(notice), files=art_files(cfg().footer),
                   allowed_mentions=discord.AllowedMentions.none(), nonce=str(ctx.message.id))


@bot.command(name="cmds", aliases=["commands"])
@commands.guild_only()
async def command_list(ctx):
    ui = discord.ui
    admin = (
        "**Administrators**\n"
        "`!setup` Configure this server.\n"
        "`!ticketpanel` Post the assistance panel.\n"
        "`!dashboard` Post the community dashboard.\n"
        "`!departments` Post the department directory and join links.\n"
        "`!verify` Post the verification panel.\n"
        "`!roleall <role>` Assign a role to everyone after confirmation."
    )
    if main_server(ctx.guild):
        admin += "\n`!verifylock [off]` Hide channels from unverified members or restore visibility."
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(
        ui.TextDisplay(dashboard_heading("Command Guide")),
        ui.TextDisplay("Use `!cmds` or `!commands` to open this guide."),
        ui.Separator(),
        ui.TextDisplay(
            "**Staff**\n"
            "`!adduser @member` Give someone access to this ticket and its history. A user ID also works.\n"
            "`!escalate` Move this ticket up one support level.\n"
            "`!deescalate` Move this ticket down one support level.\n"
            "`!say <message>` Post a message as the bot."
        ),
        ui.Separator(),
        ui.TextDisplay(admin),
        ui.Separator(),
        ui.TextDisplay(
            "**Bot owner**\n"
            "`!globalban <user ID> [reason]` Ban a user across connected servers.\n"
            "`!unglobalban <user ID> [reason]` Lift a global ban."
        ),
        footer(),
    ))
    await ctx.send(view=view, files=art_files(cfg().footer), allowed_mentions=discord.AllowedMentions.none(),
                   nonce=str(ctx.message.id))


async def route_ticket(ctx, step):
    if not is_staff(ctx.author):
        return await ctx.send("Only staff can change a ticket's support level.", delete_after=8)
    if not isinstance(ctx.channel, discord.TextChannel) or ctx.channel.category_id != cfg().category:
        return await ctx.send("Use this command inside an active Assistance ticket.", delete_after=8)
    if ctx.channel.id in closing:
        return await ctx.send("This ticket is being archived.", delete_after=5)
    async with route_lock:
        try:
            channel = await ctx.guild.fetch_channel(ctx.channel.id)
            state = ticket_state(channel)
            if not state or channel.category_id != cfg().category:
                return await ctx.send("This channel is not an active Assistance ticket.", delete_after=8)
            owner, level, last_command = state
            if ctx.message.id <= last_command:
                return
            new_level = level + step
            if not 0 <= new_level < len(cfg().teams):
                return await ctx.send(f"This ticket is already at the **{cfg().teams[level][1]}** level.", delete_after=8)
            if not cfg().teams[new_level][0]:
                return await ctx.send("That escalation role hasn't been set in !setup.", delete_after=8)
            role_id, name = cfg().teams[new_level]
            role = ctx.guild.get_role(role_id)
            if not role or role.is_default() or role.managed:
                return await ctx.send(f"Unable to find the **{name}** role. The ticket level hasn't changed.")

            # Keep Staff and the requester in the conversation. Remove the departing
            # team's ticket-specific access when stepping back down.
            overwrites = channel.overwrites
            if step < 0:
                previous = ctx.guild.get_role(cfg().teams[level][0])
                if previous:
                    overwrites.pop(previous, None)
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
            topic = f"fsrp:{owner}:{cfg().staff}:{new_level}:{ctx.message.id}"
            updated = await channel.edit(topic=topic, overwrites=overwrites,
                                         reason=f"Ticket routed to {name} by {ctx.author.id}")
        except discord.HTTPException:
            logging.exception("Ticket routing failed in %s", ctx.channel.id)
            return await ctx.send("Could not update this ticket. Check Manage Channels and Manage Roles.")
        verb = "Escalated" if step > 0 else "De-escalated"
        try:
            await updated.send(view=decorated_notice(f"**{verb} to {name}**  \u00b7  {role.mention}\n-# Requested by {ctx.author.mention}"),
                               files=art_files(cfg().footer), allowed_mentions=ping_only(role), nonce=str(ctx.message.id))
        except discord.HTTPException:
            logging.exception("Ticket notification failed in %s", channel.id)
            return await ctx.send(f"Ticket moved to **{name}**, but the notification failed.")
        await check_ping(updated, role)


@bot.command()
@commands.guild_only()
async def escalate(ctx):
    await route_ticket(ctx, 1)


@bot.command()
@commands.guild_only()
async def deescalate(ctx):
    await route_ticket(ctx, -1)


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def ticketpanel(ctx):
    if not cfg().staff or not cfg().category or not cfg().transcript_channel:
        return await ctx.send("Run !setup and complete Ticket routing first.", delete_after=10)
    staff = ctx.guild.get_role(cfg().staff)
    category = ctx.guild.get_channel(cfg().category)
    if not isinstance(category, discord.CategoryChannel):
        return await ctx.send(f"I cannot find ticket category {cfg().category}. Check the category ID and my access.")
    if not staff or staff.is_default() or staff.managed:
        return await ctx.send("Choose a dedicated staff role.")
    async with panel_lock:
        await publish_panel(ctx)


panel_lock = asyncio.Lock()


def is_assistance_panel(message, bot_id):
    if (message.author.id != bot_id or message.content or message.embeds
            or len(message.components) != 1):
        return False
    card = message.components[0].to_dict()
    items = card.get("components", [])
    return (card["type"] == 17
            and any(item.get("accessory", {}).get("custom_id", "").startswith(("flmenu:open:", "fsrp:open:"))
                    for item in items))


async def publish_panel(ctx):
    panels = []
    if ctx.channel.permissions_for(ctx.me).read_message_history:
        try:
            async for msg in ctx.channel.history(limit=100):
                if is_assistance_panel(msg, ctx.me.id):
                    panels.append(msg)
        except discord.Forbidden:
            logging.warning("Cannot read panel history in %s", ctx.channel.id)

    image = await get_banner(ctx.channel) if cfg().assistance == BANNER_URL else None
    view = assistance_view() if image else assistance_view(art_url(cfg().assistance))
    def panel_files():
        files = art_files(cfg().assistance, cfg().footer)
        if image:
            files.append(discord.File(io.BytesIO(image), filename=BANNER_NAME))
        return files

    # Keep the pinned panel if present, otherwise refresh the newest one.
    panels.sort(key=lambda msg: msg.pinned, reverse=True)
    while panels:
        current = panels.pop(0)
        try:
            await current.edit(view=view, attachments=panel_files())
        except discord.NotFound:
            continue
        for duplicate in panels:
            if not duplicate.pinned:
                try:
                    await duplicate.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    logging.warning("Could not remove duplicate panel %s", duplicate.id)
        return

    # discord.py enforces nonce uniqueness across overlapping bot instances.
    await ctx.send(view=view, nonce=str(ctx.message.id), files=panel_files())


BANNER_URL = "https://media.discordapp.net/attachments/1584354612591337492/1585384209906667641/Assistance.png?ex=6b2ec91a&is=6b2d779a&hm=8dc95f88a97b4edb9de713647ff61193efbb6ef8970470d825f989bae7c19618&format=webp&quality=lossless"
BANNER_NAME = "florida-assistance.webp"
banner_data = None


async def get_banner(channel=None):
    global banner_data
    if banner_data:
        return banner_data
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
            async with session.get(BANNER_URL) as response:
                if response.status == 200 and response.content_type.startswith("image/"):
                    banner_data = await response.read()
                    logging.info("Florida banner loaded: %d bytes", len(banner_data))
                    return banner_data
    except (aiohttp.ClientError, TimeoutError):
        pass
    # Discord refreshes signed links when a message is fetched again.
    source = bot.get_channel(1584354612591337492)
    for room, original in ((source, True), (channel, False)):
        if room is None:
            continue
        try:
            around = discord.Object(id=1585384209906667641) if original else None
            async for msg in room.history(limit=100, around=around):
                for a in msg.attachments:
                    if a.id == 1585384209906667641 or (
                            msg.author.id == bot.user.id and a.filename == BANNER_NAME):
                        banner_data = await a.read()
                        logging.info("Florida banner restored from Discord")
                        return banner_data
        except discord.HTTPException:
            continue
    logging.warning("Could not cache Florida banner")
    return None


DASHBOARD_TOP = "https://images-ext-1.discordapp.net/external/SY8f34sSKGW6Jt01de-FgtmqzHzQWxvfZSFk2HH-EpA/https/config.monolithtech.cc/api/public/banners/fc386eed82cd8280/55a53ac1d6658cf760e27a4cfa3ccfa4b80aadc4aff9552a6616b23a7dfe9dd4.png?format=webp&quality=lossless"
REGULATIONS_TOP = "https://images-ext-1.discordapp.net/external/aNv-oySSzoHZmZ6I62zObwNtyiWGQ4HiIr-7kel8Q2M/https/config.monolithtech.cc/api/public/banners/6c75c6c3c7d757dd/4e0cb2528d483ab1a6aade18c3631432b9fb93a9e1c2f3572c1a387de3830d0a.png?format=webp&quality=lossless&width=640&height=192"
LEGACY_DASH_MENU = "florida:dashboard:menu"
WHITELIST_GROUP = "845446562"
WHITELIST_URL = f"https://www.roblox.com/communities/{WHITELIST_GROUP}/Florida-State-Roleplay-Whitelisted-Team#!/about"
WHITELIST_ROLES = {1584365867360059493, 1584365939980509184, 1584365993277259786}
MAIN_WHITELIST_ROLES = {1586127691592241344, 1586127694599553215, 1586127689549357090}
WHITELIST_TOP = DASHBOARD_TOP
WHITELIST_ACCEPT = "florida:whitelist:"
accepting = set()
DASH_OPTIONS = (
    ("discord", "Discord Rules", "Read before posting in Discord."),
    ("game", "In-Game Rules", "Read before joining an ER:LC session."),
    ("group", "Whitelisted Group", "Check eligibility and join the Roblox group."),
    ("notifications", "Notifications", "Choose which pings you receive."),
)
# Bump the version when adding options so older workers ignore the new menu.
DASH_MENU = "florida:dashboard:menu:v5"
DASH_MENU_IDS = {LEGACY_DASH_MENU, "florida:dashboard:menu:v2", "florida:dashboard:menu:v3",
                 "florida:dashboard:menu:v4", DASH_MENU}

DISCORD_RULES = (
    ("Nicknames", "Use your Roblox username as your Discord nickname. Department members must put their callsign first, as in \u0060[callsign] | [Roblox username]\u0060."),
    ("Profanity", "Mild swearing is allowed. Excessive or harsh profanity will result in moderation."),
    ("Advertising", "Do not advertise to members, including through DMs. You may apply for a partnership. Unauthorized advertising will result in a ban."),
    ("English", "Use English in Florida State Roleplay so staff can moderate conversations."),
    ("Drama", "Keep personal disputes out of the server. Resolve disagreements privately. Disruptive behavior may result in a ban."),
    ("NSFW", "Do not share NSFW content. Violations will result in a blacklist and ban."),
    ("Pinging", "Only ping Directive+ for a valid reason. Do not ping more than four members in a single message."),
    ("Respect", "Treat everyone with respect, regardless of rank or permissions. Hate speech and bullying are prohibited."),
)

GAME_RULES = (
    ("Random Deathmatch (RDM)", "Do not kill another player without a valid roleplay reason."),
    ("Vehicle Deathmatch (VDM)", "Do not use a vehicle to injure or kill another player."),
    ("Safezones", "All spawn areas are safezones. Do not roleplay or attack anyone inside a safezone."),
    ("Fail Roleplay (FRP)", "Keep actions realistic. Mass FRP is a major offense. **Police vehicles** cannot be used for crimes. Suspects may not enter an officer's car to force a ride. Use civilian vehicles for illegal roleplay. **Powergaming** is prohibited. Do not force outcomes or contradict what the game shows, such as claiming clear windows are tinted or a firearm is an airsoft gun."),
    ("Unrealistic Driving", "Do not drive recklessly, exceed 125 MPH, weave through lanes, or drive against traffic without priority. **ATVs** must stay off public roads. Use trails or areas like High Rock Park."),
    ("New Life Rule (NLR)", "After respawning, do not use information, grudges, or intelligence from your previous life."),
    ("Fear Roleplay", "React realistically to threats. If someone points a weapon at you, you cannot simply draw and shoot."),
    ("Evading Law Enforcement", "Flee only for a valid roleplay reason, such as being wanted, driving a stolen vehicle, using a stolen plate, or carrying illegal items. Fleeing a stop with nothing to hide is Fail Roleplay."),
    ("Peacetimer", "Respect the peace timer after respawning. Do not attack anyone or engage in combat during this period."),
    ("Realistic Avatars", "No troll or cartoon avatars. **Animal roleplay** requires Management or higher approval. Animals cannot drive, speak, use firearms, or act human. **Civilians** may not wear tactical gear such as plate carriers, tactical vests, duty belts, or military equipment."),
    ("Exploits & Tool Abuse", "Do not exploit ER:LC bugs, use unauthorized third-party tools, or bypass the chat filter."),
    ("Staff Cooperation", "Follow staff instructions and do not disrupt staff scenes. Impersonating, evading, or disrespecting staff increases penalties."),
    ("Intent to Roleplay", "Participate actively. No intent to roleplay (NITRP) and leaving mid-scene to avoid consequences (LTAP) are prohibited."),
    ("Organized Crime Group Limit", "Organized crime is limited to **three participants** unless a larger group has prior approval. Failure to stop within five minutes may result in warnings or removal. **Spray paint** requires whitelist status or membership in a registered Civilian Operations gang. Spray only on walls, never floors."),
    ("Priority Scene Limits", "Limit priority scenes to **four participants and two vehicles**. Civilians may not join RTO by taking an officer's radio. Do not play on LEO, Fire, or DOT teams while in a priority scene."),
    ("Additional Actors", "Only civilians present when a scene starts may participate. Do not pull up to an active stop, crash, or arrest to get involved. The sole exception is a scene with **4+ LEO**. News crews and other roleplay intended to enhance the scene may attend."),
)


DASH_LOGO = "<:Palm_Beach_Logo:1585139865035481280>"


def dashboard_heading(title, icon="logo"):
    emoji = cfg().icons.get(icon) or cfg().icons.get("logo") or cfg().logo
    return f"## {emoji}  {title}"


def ticket_heading(title, icon):
    emoji = cfg().icons.get(icon)
    return f"## {emoji}  {title}" if emoji else f"## {title}"


def dashboard_view():
    ui = discord.ui
    menu = ui.Select(
        custom_id=DASH_MENU, placeholder="Choose a dashboard section",
        options=[discord.SelectOption(label=label, value=key, description=desc, emoji=cfg().icons.get(key))
                 for key, label, desc in cfg().options],
    )
    card = ui.Container(
        gallery(art_url(cfg().dashboard)),
        ui.TextDisplay(dashboard_heading(f"Welcome to {cfg().brand}")),
        ui.Separator(),
        ui.TextDisplay(cfg().dashboard_text),
        ui.ActionRow(menu),
        footer(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


def dashboard_page(key):
    ui = discord.ui
    card = ui.Container()
    art = [cfg().footer]
    if key == "discord" or cfg().primary:
        art.insert(0, cfg().rules)
        card.add_item(gallery(art_url(cfg().rules)))
    if key == "discord":
        title = "Discord Regulations"
        intro = "These rules apply to all Florida State Roleplay communications. Violations may result in moderation. Rules may change at any time."
        rules = DISCORD_RULES
    elif key == "game":
        title = "In-Game Rules"
        intro = "Follow these rules during Florida State Roleplay sessions. Staff may take moderation action for violations."
        rules = GAME_RULES
    else:
        raise ValueError("Unknown rules page")
    card.add_item(ui.TextDisplay(dashboard_heading(title, key) + "\n*" + intro.replace("Florida State Roleplay", cfg().brand) + "*"))
    for n, (label, text) in enumerate(rules, 1):
        text = text.replace("Florida State Roleplay", cfg().brand)
        card.add_item(ui.Separator())
        card.add_item(ui.TextDisplay(f"\u0060{n:02d}\u0060  **__{label}__**\n{text}"))
    card.add_item(footer())
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view, art_files(*art)


NOTIFICATIONS_TOP = "https://media.discordapp.net/attachments/1584354612591337492/1585385020166639838/Notifications.png?ex=6b2ec9db&is=6b2d785b&hm=9277eeba8e19d8e26008bff4c5e34d4b5312a6803129ef3774a97eea16f82c8f&format=webp&quality=lossless"
ICON_NAMES = {
    "department": ("department", "badge"),
    "event": ("clock", "EventTeamLogo_Old"),
    "giveaway": ("BlueRibbon", "RobuxIcon"),
    "poll": ("vote", "chart"),
    "session": ("ERLC", "RobloxLogo"),
    "shouts": ("alert", "notifications"),
    "notifications": ("notifications",),
    "discord": ("DiscordLogo", "discord"),
    "game": ("ERLC", "RobloxLogo"),
    "group": ("community", "people", "RobloxLogo"),
    "qualified": ("whitecheck", "checkmark", "check"),
    "ineligible": ("whitecross", "cross"),
    "question": ("support", "info"),
    "report": ("Report", "reports"),
    "appeal": ("legal", "moderate"),
    "purchase": ("cart",),
    "claim": ("whitecheck", "checkmark"),
    "close": ("whitecross", "cross"),
    "wave": ("Wave_animated",),
}
icons = {}
MAIN_ICONS = {
    "logo": ("star", "badge"), "mailbox": ("mail", "ticket"),
    "verification": ("shieldv2", "badge"), "ticket": ("ticket", "mail"),
    "transcript": ("whitefolder", "paper"), "discord": ("book",),
    "game": ("controller", "game"), "notifications": ("notificationbell", "bell"),
    "news": ("pc_news", "announcement"), "session": ("game", "robloxlogo"),
    "group": ("robloxlogo", "roblox"), "qualified": ("check_white",), "ineligible": ("cross_white",),
    "question": ("questionmark", "info"), "report": ("warn", "handcuffs"),
    "appeal": ("signature", "paper"), "purchase": ("shoppingbag", "robux"),
    "claim": ("check_white",), "close": ("cross_white",),
    "wave": ("bwave",), "status": ("info",),
}


def match_icons(guild):
    usable = {emoji.name.casefold(): emoji for emoji in guild.emojis if emoji.is_usable()}
    names = ICON_NAMES | MAIN_ICONS if cfg().primary else ICON_NAMES
    cfg().icons.clear()
    for key, aliases in names.items():
        for alias in aliases:
            if alias.casefold() in usable:
                cfg().icons[key] = usable[alias.casefold()]
                break
    if cfg().primary:
        logging.info("Main emoji matches %d/%d missing=%s", len(MAIN_ICONS.keys() & cfg().icons.keys()),
                     len(MAIN_ICONS), sorted(MAIN_ICONS.keys() - cfg().icons.keys()))


async def load_discord_artwork(label, url, attachment_id):
    if url in artwork:
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get(url) as response:
                if response.status == 200 and response.content_type in ("image/webp", "image/png"):
                    data = await response.read()
                    if data and len(data) < 8_000_000:
                        artwork[url] = (f"{label}.{response.content_type.split('/')[-1]}", data)
                        logging.info("Loaded %s artwork (%d bytes)", label, len(data))
                        return
    except (aiohttp.ClientError, TimeoutError):
        pass
    room = bot.get_channel(1584354612591337492)
    if room:
        try:
            around = discord.Object(id=attachment_id)
            async for msg in room.history(limit=100, around=around):
                for a in msg.attachments:
                    if a.id == attachment_id and a.size < 8_000_000:
                        data = await a.read()
                        if data:
                            artwork[url] = (f"{label}.png", data)
                            logging.info("Restored %s artwork from Discord", label)
                            return
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
            pass
    logging.warning("%s artwork unavailable, using original URL", label)


PING_ROLES = (
    1584365326261424209, 1584365313154220122, 1584365274172231831,
    1584365130664255488, 1584365382284738622, 1584365479378558986,
)
MAIN_PINGS = {1586127701939458080: "news", 1586127703403274423: "session"}
PING_ICONS = ("department", "event", "giveaway", "poll", "session", "shouts")
PING_PREFIX = "florida:ping:"
changing_notifications = set()


def can_assign_ping(role):
    if not role or role.id in cfg().protected or role.id not in cfg().pings or not role.is_assignable():
        return False
    p = role.permissions
    return (role.guild.me.guild_permissions.manage_roles
            and not (p.administrator or p.manage_roles or p.manage_guild
                     or p.ban_members or p.kick_members or p.moderate_members))


def notification_page(member, selected=None, notice=None):
    ui = discord.ui
    if selected is None:
        selected = {r.id for r in member.roles}
    card = ui.Container(
        gallery(art_url(cfg().notifications)),
        ui.TextDisplay(dashboard_heading("Notifications", "notifications")),
        ui.TextDisplay("Select a role to receive its pings. A checkmark shows which roles you have. Select one again to remove it."),
        ui.Separator(),
    )
    unavailable = False
    for start in range(0, len(cfg().pings), 3):
        row = ui.ActionRow()
        for index, rid in enumerate(cfg().pings[start:start+3], start+1):
            role = member.guild.get_role(rid)
            enabled = rid in selected
            action = "remove" if enabled else "add"
            available = can_assign_ping(role)
            unavailable |= not available
            label = role.name if role else f"Unavailable role {index}"
            row.add_item(ui.Button(
                label=(("\u2713 " if enabled else "") + label)[:80], disabled=not available,
                emoji=cfg().icons.get(MAIN_PINGS.get(rid, PING_ICONS[index-1])) or cfg().icons.get("notifications") or cfg().logo,
                style=discord.ButtonStyle.secondary,
                custom_id=f"{PING_PREFIX}{member.id}:{rid}:{action}",
            ))
        card.add_item(row)
    if unavailable:
        card.add_item(ui.TextDisplay("-# A disabled role needs attention from a server administrator."))
    if notice:
        card.add_item(ui.TextDisplay(notice))
    card.add_item(footer())
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view, art_files(cfg().notifications, cfg().footer)


async def change_notification(i, key):
    parts = key.removeprefix(PING_PREFIX).split(":")
    if (len(parts) != 3 or parts[0] != str(i.user.id)
            or parts[1] not in {str(r) for r in cfg().pings} or parts[2] not in ("add", "remove")):
        return await i.response.send_message("Open Notifications from your dashboard.", ephemeral=True)
    rid = int(parts[1])
    role = i.guild.get_role(rid)
    if not can_assign_ping(role):
        return await i.response.send_message("I cannot manage this notification role. Please contact staff.", ephemeral=True)
    lock_key = (i.guild.id, i.user.id)
    if lock_key in changing_notifications:
        return await i.response.send_message("Your previous selection is still saving. Please try again shortly.", ephemeral=True)
    changing_notifications.add(lock_key)
    try:
        selected = {r.id for r in i.user.roles}
        add = parts[2] == "add"
        notice = None
        if add != (rid in selected):
            # The action in the button ID makes a repeated click safe across workers.
            update = i.user.add_roles if add else i.user.remove_roles
            task = asyncio.create_task(update(role, reason="Member notification preference", atomic=True))
            try:
                done, _ = await asyncio.wait({task}, timeout=1.4)
                if not done:
                    await i.response.defer()
                await task
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
                logging.warning("Notification role %s failed: %s", rid, getattr(exc, "status", type(exc).__name__))
                notice = "I couldn't update this role. Please try again or contact staff."
            else:
                if add:
                    selected.add(rid)
                else:
                    selected.discard(rid)
                notice = f"{'Added' if add else 'Removed'} **{discord.utils.escape_markdown(role.name)}**."
        view, files = notification_page(i.user, selected, notice)
        edit = i.edit_original_response if i.response.is_done() else i.response.edit_message
        await edit(view=view, attachments=files, allowed_mentions=discord.AllowedMentions.none())
    finally:
        changing_notifications.discard(lock_key)


async def refresh_notification_menu(guild):
    # Update existing dashboard menus in place after a feature or icon change.
    for channel in guild.text_channels:
        if "dashboard" not in channel.name.lower():
            continue
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.read_message_history):
            continue
        try:
            async for message in channel.history(limit=100):
                if not is_dashboard(message, bot.user.id):
                    continue
                view = discord.ui.LayoutView.from_message(message, timeout=None)
                menu = next((item for item in view.walk_children()
                             if getattr(item, "custom_id", None) in DASH_MENU_IDS), None)
                wanted = [(key, label, desc, getattr(cfg().icons.get(key), "id", None))
                          for key, label, desc in cfg().options]
                if menu and (menu.custom_id != DASH_MENU or
                             [(o.value, o.label, o.description, getattr(o.emoji, "id", None))
                              for o in menu.options] != wanted):
                    await message.edit(view=dashboard_view(), attachments=art_files(cfg().dashboard, cfg().footer))
                    logging.info("Refreshed existing dashboard menu")
                current = await channel.fetch_message(message.id)
                check = discord.ui.LayoutView.from_message(current, timeout=None)
                options = [(o.value, o.label, o.description)
                           for item in check.walk_children() if getattr(item, "custom_id", None) == DASH_MENU
                           for o in item.options]
                logging.info("Live versioned dashboard matches all options: %s", tuple(options) == cfg().options)
        except discord.HTTPException as exc:
            logging.warning("Dashboard refresh unavailable: %s", exc.status)


def eligible_roles(member):
    return [role for role in member.roles if role.id in cfg().whitelist_roles]


def whitelist_view(member, account, notice="", accepted=False, retry=False):
    ui = discord.ui
    roles = eligible_roles(member)
    available = [role.mention for role in member.guild.roles if role.id in cfg().whitelist_roles]
    yes = cfg().icons.get("qualified") or "✅"
    no = cfg().icons.get("ineligible") or "❌"
    status = (f"{yes}  **Qualified** · {roles[-1].mention}" if roles
              else f"{no}  **Not qualified** · You need one of the roles above.")
    if account:
        uid = int(account["id"])
        name = clean(account["name"])
        status += f"\n{yes}  **Linked** · [@{name}](https://www.roblox.com/users/{uid}/profile)"
    else:
        uid = 0
        status += ("\n**Roblox lookup delayed** · Select **Check Status** to try again." if retry
                   else f"\n{no}  **Link unconfirmed** · Verify with Monolith, then reopen this menu.")

    row = ui.ActionRow(ui.Button(label="Join Group", emoji=cfg().icons.get("group"), url=WHITELIST_URL))
    steps = ("1. Select **Join Group** and request to join with your linked Roblox account.\n"
             "2. Return here and select **Accept Me**.\n"
             "-# You need a pending request before you can be accepted.")
    verified = bool(member.get_role(cfg().verified))
    if account and not verified:
        status += f"\n{no}  **Verification required** · Complete verification in this server."
    if not os.getenv("ROBLOX_API_KEY") or retry:
        steps = ("1. Select **Join Group** and request to join with your linked Roblox account.\n"
                 "2. Open an **Assistance** ticket for staff review.\n"
                 "-# Automatic approval is unavailable while verification or group access is offline.")
    enabled = bool(os.getenv("ROBLOX_API_KEY") and roles and uid and verified and not accepted)
    row.add_item(ui.Button(label="Accepted" if accepted else "Accept Me", emoji=cfg().icons.get("qualified"),
                           style=discord.ButtonStyle.secondary, disabled=not enabled,
                           custom_id=f"{WHITELIST_ACCEPT}{member.id}:{uid}:{WHITELIST_GROUP}"))
    if retry:
        row.add_item(ui.Button(label="Check Status", emoji=cfg().icons.get("status"), style=discord.ButtonStyle.secondary,
                               custom_id=f"{WHITELIST_ACCEPT}{member.id}:retry"))
    card = ui.Container(
        gallery(art_url(cfg().whitelist)),
        ui.TextDisplay(dashboard_heading("Whitelisted Roblox Group", "group")),
        ui.TextDisplay(f"{cfg().icons.get('group') or ''} **Who qualifies**\n"
                       "-# You need one of these server roles\n" + (" · ".join(available) or "Staff are setting up eligible roles.")),
        ui.Separator(),
        ui.TextDisplay("**Your status**\n" + status + (f"\n{notice}" if notice else "")),
        ui.Separator(),
        ui.TextDisplay("**How to get in**\n" + steps) if not accepted else ui.TextDisplay("**Access approved**"),
        row, footer(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view, art_files(cfg().whitelist, cfg().footer)


async def check_whitelist_access():
    # Read-only. Never log the API key, account data or pending requests.
    key = os.getenv("ROBLOX_API_KEY", "").strip()
    if not key:
        return
    url = f"https://apis.roblox.com/cloud/v2/groups/{WHITELIST_GROUP}/join-requests"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7)) as session:
            async with session.get(url, headers={"x-api-key": key}, allow_redirects=False,
                                   params={"maxPageSize": 1}) as r:
                if r.status == 200 and isinstance(await r.json(), dict):
                    logging.info("Roblox whitelist read access confirmed for group %s", WHITELIST_GROUP)
                    return
                else:
                    body = (await r.text()).lower()
                    reason = next((s for s in ("ip address", "scope", "permission", "invalid api key",
                                                "expired", "filter", "group not found", "not_found",
                                                "not found", "invalid group", "invalid key",
                                                "not authorized", "not enabled", "forbidden") if s in body), "unknown")
                    logging.warning("Roblox whitelist read check HTTP %s (%s)", r.status, reason)
            async with session.get(f"https://groups.roblox.com/v1/groups/{WHITELIST_GROUP}",
                                   allow_redirects=False) as public:
                info = await public.json() if public.status == 200 else {}
                logging.info("Roblox whitelist public group HTTP %s, ID matches=%s, manual approval=%s",
                             public.status, str(info.get("id")) == WHITELIST_GROUP,
                             info.get("publicEntryAllowed") is False)
            async with session.get(url.rsplit("/", 1)[0], headers={"x-api-key": key},
                                   allow_redirects=False) as cloud:
                logging.info("Roblox whitelist group read HTTP %s", cloud.status)
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        logging.warning("Roblox whitelist read check unavailable (%s)", type(exc).__name__)


async def approve_pending(member, uid):
    # Use only the request returned for this exact Roblox user in the configured group.
    path = f"groups/{WHITELIST_GROUP}/join-requests"
    cloud = "https://apis.roblox.com/cloud/v2/"
    headers = {"x-api-key": os.environ["ROBLOX_API_KEY"].strip()}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7)) as session:
        async with session.get(cloud + path, headers=headers, allow_redirects=False,
                               params={"filter": f"user == 'users/{uid}'"}) as response:
            if response.status == 404:
                return "No pending request found. If you haven't joined yet, request access on Roblox first.", False
            if response.status != 200:
                logging.warning("Roblox whitelist lookup HTTP %s", response.status)
                return "Roblox couldn't check your request. Try again later or contact staff.", False
            data = await response.json()
        request = next((item["path"] for item in data.get("groupJoinRequests", [])
                        if item.get("user") == f"users/{uid}"
                        and re.fullmatch(path + r"/[0-9]+", item.get("path", ""))), None)
        if not request:
            return "No pending request found. If you're not already a member, request to join on Roblox first.", False
        current = await member.guild.fetch_member(member.id)
        if (not eligible_roles(current) or not current.get_role(cfg().verified)
                or current.nick != member.nick):
            return "Your roles or linked profile changed. Reopen Whitelisted Group.", False
        async with session.post(cloud + request + ":accept", headers=headers, json={},
                                allow_redirects=False) as response:
            if response.status == 200:
                return "Your join request was accepted. Welcome to the group!", True
            if response.status in (404, 409):
                return "This request is no longer pending. Check your membership on Roblox.", False
            logging.warning("Roblox whitelist approval HTTP %s", response.status)
            return "Roblox couldn't approve your request. Try again later or contact staff.", False


async def whitelist_action(i, key=None):
    if not cfg().whitelist_roles:
        return await i.response.send_message("Whitelisting is not enabled for this server.", ephemeral=True)
    if key and (not i.message.flags.ephemeral or not key.startswith(f"{WHITELIST_ACCEPT}{i.user.id}:")):
        return await i.response.send_message("Open Whitelisted Group from your dashboard.", ephemeral=True)
    if i.user.id in accepting:
        return await i.response.send_message("Your request is already being checked.", ephemeral=True)
    accepting.add(i.user.id)
    try:
        refresh = key == f"{WHITELIST_ACCEPT}{i.user.id}:retry"
        approving = bool(key and not refresh)
        if approving:
            await i.response.defer(thinking=False)
        member, account, notice, accepted = i.user, None, "", False
        retry = False
        try:
            # Answer the select directly so a blocked webhook edit cannot strand a loading message.
            async with asyncio.timeout(22 if approving else 1.55):
                if approving:
                    member = await i.guild.fetch_member(i.user.id)
                account = await linked_account(i.guild, i.user.id)
                if approving and account and eligible_roles(member) and member.get_role(cfg().verified):
                    uid = int(account["id"])
                    if key != f"{WHITELIST_ACCEPT}{member.id}:{uid}:{WHITELIST_GROUP}":
                        notice = "Your account or group changed. Review your details before trying again."
                    elif os.getenv("ROBLOX_API_KEY"):
                        notice, accepted = await approve_pending(member, uid)
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, LinkUnavailable) as exc:
            logging.warning("Whitelist status unavailable (%s)", type(exc).__name__)
            retry = not account
            if approving:
                notice = "Couldn’t confirm your status. Check Roblox and try again shortly."
        view, files = whitelist_view(member, account, notice, accepted, retry)
        if not key:
            return await i.response.send_message(view=view, files=files, ephemeral=True,
                                                 allowed_mentions=discord.AllowedMentions.none())
        edit = i.edit_original_response if approving else i.response.edit_message
        await edit(view=view, attachments=files, allowed_mentions=discord.AllowedMentions.none())
    finally:
        accepting.discard(i.user.id)


async def select_dashboard(i):
    values = i.data.get("values", [])
    if len(values) != 1 or values[0] not in {key for key, _, _ in cfg().options}:
        return await i.response.send_message("Reopen the dashboard menu and select an option.", ephemeral=True)
    if values[0] == "group":
        await whitelist_action(i)
    else:
        view, files = notification_page(i.user) if values[0] == "notifications" else dashboard_page(values[0])
        await i.response.send_message(view=view, files=files, ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
    logging.info("Sent private dashboard page: %s", values[0])
    # Reset the selection without replacing the panel or its uploaded artwork.
    try:
        if i.data.get("custom_id") != DASH_MENU:
            return await i.message.edit(view=dashboard_view(), attachments=art_files(cfg().dashboard, cfg().footer))
        reset = discord.ui.LayoutView.from_message(i.message, timeout=None)
        await i.message.edit(view=reset)
    except discord.HTTPException as exc:
        logging.warning("Dashboard menu reset failed (%s)", exc.status)


def is_dashboard(message, bot_id):
    # Match both original top-level action rows and rows nested in a container.
    def has_menu(component):
        return component.get("custom_id") in DASH_MENU_IDS or any(
            has_menu(child) for child in component.get("components", [])
        )
    return message.author.id == bot_id and any(has_menu(item.to_dict()) for item in message.components)


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def dashboard(ctx):
    async with panel_lock:
        view = dashboard_view()
        if ctx.channel.permissions_for(ctx.me).read_message_history:
            async for msg in ctx.channel.history(limit=100):
                if is_dashboard(msg, ctx.me.id):
                    try:
                        await msg.edit(view=view, attachments=art_files(cfg().dashboard, cfg().footer))
                        return
                    except discord.NotFound:
                        continue
        await ctx.send(view=view, files=art_files(cfg().dashboard, cfg().footer), nonce=str(ctx.message.id))


@dashboard.error
async def dashboard_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("Only administrators can post the dashboard.", delete_after=6)
    logging.error("Dashboard failed: %s", str(error)[:350])
    await ctx.send("Could not post the dashboard. Check my channel, file, and embed permissions.", delete_after=12)


DEPARTMENT_CARD_ID = 1586257515
DEPARTMENTS = (
    ("Florida Highway Patrol", "Highway patrol, traffic enforcement and crash investigations.", "RZvCN2Wm6K"),
    ("Miami-Dade Sheriff Office", "County patrol, emergency calls and criminal investigations.", "WcCTcQ34s"),
    ("Miami Dade Fire Rescue", "Fire suppression, rescue operations and emergency medical care.", "p3nGMquZZj"),
)


def department_view():
    ui = discord.ui
    card = ui.Container(
        gallery(art_url(MAIN_ART["departments"])),
        ui.TextDisplay(dashboard_heading("Department Directory")),
        ui.TextDisplay("Join a department’s Discord to review its requirements, find open positions and apply."),
        id=DEPARTMENT_CARD_ID,
    )
    for name, description, code in DEPARTMENTS:
        card.add_item(ui.Separator())
        card.add_item(ui.Section(
            ui.TextDisplay(f"**{name}**\n{description}"),
            accessory=ui.Button(label="Join Server", url=f"https://discord.gg/{code}"),
        ))
    card.add_item(gallery(art_url(MAIN_ART["footer"])))
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def departments(ctx):
    sources = (MAIN_ART["departments"], MAIN_ART["footer"])
    if main_server(ctx.guild) and not all(source in artwork for source in sources):
        await load_main_artwork(ctx.guild)
    if not all(source in artwork for source in sources):
        return await ctx.send("The department banners are unavailable. Check the artwork archive and retry.", delete_after=15)
    async with panel_lock:
        view = department_view()
        if ctx.channel.permissions_for(ctx.me).read_message_history:
            async for msg in ctx.channel.history(limit=100):
                if (msg.author.id != ctx.me.id or msg.webhook_id or len(msg.components) != 1
                        or msg.components[0].id != DEPARTMENT_CARD_ID):
                    continue
                try:
                    await msg.edit(view=view, attachments=art_files(*sources),
                                   allowed_mentions=discord.AllowedMentions.none())
                    return
                except discord.NotFound:
                    continue
        await ctx.send(view=view, files=art_files(*sources), nonce=str(ctx.message.id),
                       allowed_mentions=discord.AllowedMentions.none())


@departments.error
async def departments_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("Only administrators can post the department directory.", delete_after=6)
    logging.error("Departments failed (%s)", type(getattr(error, "original", error)).__name__)
    await ctx.send("Could not post the directory. Check Send Messages, Attach Files and Embed Links.", delete_after=10)


MAILBOX = "<:whitemailbox:1585424067714883594>"
FORMS = {
    "question": ("Question", [
        ("What is your question?", 512, True),
        ("Is there anything else we should know?", 400, False),
    ]),
    "report": ("Report", [
        ("Who are you reporting?", 100, True),
        ("What happened?", 512, True),
        ("When and where did this happen?", 180, True),
        ("Do you have a link to evidence?", 350, False),
    ]),
    "appeal": ("Appeal", [
        ("What action are you appealing?", 180, True),
        ("When was it issued? Case ID if known", 150, True),
        ("Why should staff reconsider the decision?", 512, True),
        ("Any supporting information or evidence?", 350, False),
    ]),
    "purchase": ("Claim Purchase", [
        ("What did you purchase?", 160, True),
        ("When and where did you buy it?", 180, True),
        ("Order ID or receipt reference, if available", 150, False),
        ("What item or perk are you missing?", 400, True),
    ]),
}


OPEN_IDS = (f"flmenu:open:{STAFF_ID}:{CATEGORY_ID}", f"fsrp:open:{STAFF_ID}:{CATEGORY_ID}")
CHANNEL_NAMES = {"question": "question", "report": "report", "appeal": "appeal", "purchase": "claim-purchase"}


def ticket_name(kind, username, user_id):
    slug = re.sub(r"[^a-z0-9_-]+", "-", username.lower()).strip("-")
    return f"{cfg().slugs[kind]}-{slug or user_id}"


def assistance_view(url="attachment://" + BANNER_NAME):
    ui = discord.ui
    mailbox = cfg().icons.get("mailbox") or cfg().mailbox
    control = ui.Button(label=cfg().button, style=discord.ButtonStyle.secondary, emoji=mailbox,
                        custom_id=f"flmenu:open:{cfg().staff}:{cfg().category}")
    card = ui.Container(
        gallery(url),
        ui.TextDisplay(f"## {mailbox}  {cfg().title}"),
        ui.Separator(),
        ui.Section("**Need help?**\n" + cfg().description,
                   accessory=control),
        footer(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


def category_menu(owner):
    view = discord.ui.View(timeout=180)
    for kind, (label, _) in cfg().forms.items():
        view.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, emoji=cfg().icons.get(kind), row=1 if kind == "purchase" else 0,
                                        custom_id=f"flmenu:form:{kind}:{owner}"))
    return view


@ticketpanel.error
async def panel_error(ctx,error):
    if isinstance(error,commands.MissingPermissions):
        return await ctx.send("Only administrators can post this panel.")
    if isinstance(error,commands.UserInputError):
        return await ctx.send("Use !ticketpanel.")
    logging.error("Panel failure: %s",error)
    await ctx.send("Could not post the panel. Check my channel and attachment permissions.")

class LinkUnavailable(Exception):
    pass


MONOLITH_APP_ID = 1535138711816118333
FLORIDA_GUILD_ID = 1036752281858744410
MAIN_GUILD_ID = 1397714170157338667
MAIN_ART_CHANNEL = 1584699010256740542
MAIN_IMAGES = {
    "departments": 1586257515145076736,
    "footer": 1586257551694237819,
    "verification": 1586257599286878219,
    "assistance": 1586257640961609852,
    "dashboard": 1586257683508625563,
    "rules": 1586257733307343069,
    "notifications": 1586257809761247232,
    "transcript": 1586257831211049052,
}
MAIN_ART = {slot: f"guild:{MAIN_GUILD_ID}:default:{image_id}"
            for slot, image_id in MAIN_IMAGES.items()}


async def fetch_main_image(session, slot, url):
    image_id = MAIN_IMAGES[slot]
    path = f"/attachments/{MAIN_ART_CHANNEL}/{image_id}/image.png"
    if not url.startswith(f"https://media.discordapp.net{path}?"):
        return
    original = "https://cdn.discordapp.com" + path + "?" + url.split("?", 1)[1].split("&format=")[0]
    for source in (url, original):
        try:
            async with session.get(source) as response:
                if response.status != 200:
                    logging.warning("Main image %s returned HTTP %s", slot, response.status)
                    continue
                data = await response.read()
                if len(data) <= 8_000_000:
                    ext = server_setup.file_type(data)
                    artwork[MAIN_ART[slot]] = (f"tlh-{slot}-{image_id}.{ext}", data)
                    return
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logging.warning("Main image %s failed (%s)", slot, type(exc).__name__)


main_art_lock = asyncio.Lock()


async def load_main_artwork(guild):
    async with main_art_lock:
        await restore_main_artwork(guild)


async def restore_main_artwork(guild):
    # Signed CDN links are needed only once. Keep the originals in the same
    # private storage used by !setup, independently of any administrator overrides.
    if not main_server(guild) or all(key in artwork for key in MAIN_ART.values()):
        return
    marker = "Tallahassee panel images " + str(MAIN_IMAGES["dashboard"])
    room = server_setup.storage(guild)
    try:
        if room and not room.permissions_for(guild.default_role).view_channel:
            async for post in room.history(limit=None):
                if post.author.id != guild.me.id or post.webhook_id or post.content != marker:
                    continue
                for image in post.attachments:
                    for slot, aid in MAIN_IMAGES.items():
                        if image.filename.rsplit(".", 1)[0] == f"tlh-{slot}-{aid}" and image.size <= 8_000_000:
                            data = await image.read()
                            server_setup.file_type(data)
                            artwork[MAIN_ART[slot]] = (image.filename, data)
                break
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError) as exc:
        logging.warning("Main artwork restore failed (%s)", type(exc).__name__)
    missing = [s for s in MAIN_IMAGES if MAIN_ART[s] not in artwork]
    logging.info("Main artwork restored from private storage %d/%d", len(MAIN_IMAGES)-len(missing), len(MAIN_IMAGES))
    if not missing:
        return
    links = os.getenv("MAIN_BANNER_URLS", "").split()
    links.append(os.getenv("DEPARTMENTS_BANNER_URL", "").strip())
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        await asyncio.gather(*(fetch_main_image(session, slot, url) for slot in missing
                               for url in links if f"/{MAIN_IMAGES[slot]}/" in url))
    missing = [s for s in MAIN_IMAGES if MAIN_ART[s] not in artwork]
    logging.info("Main artwork ready %d/%d missing=%s", len(MAIN_IMAGES)-len(missing), len(MAIN_IMAGES), missing)
    if missing or cfg().locked:
        return
    try:
        if not room:
            await server_setup.save(guild, dict(cfg().data))
            room = server_setup.storage(guild)
        if not room or room.permissions_for(guild.default_role).view_channel:
            logging.warning("Main artwork requires private storage")
            return
        archive = await room.send(marker, files=art_files(*MAIN_ART.values()),
                                  nonce=f"art{MAIN_IMAGES['dashboard']}", allowed_mentions=discord.AllowedMentions.none())
        logging.info("Main artwork archived %d images", len(archive.attachments))
    except (discord.HTTPException, ValueError, aiohttp.ClientError, TimeoutError) as exc:
        logging.warning("Main artwork archive failed (%s, %s)", type(exc).__name__, getattr(exc, "code", None))


MAIN_MEMBER = 1586127696994373782
MAIN_WELCOME = 1586127760869429389
MAIN_TICKETS = 1586127728413900872
MAIN_TRANSCRIPTS = 1586256702821634220
MAIN_VERIFICATION = 1586127712114835466
MAIN_VERIFIED = 1586127699594711173
MAIN_UNVERIFIED = 1586127700572241984
APPLICATION_CHANNEL = 1587267980667002971
APPLICATION_ROLES = (1586127682528088186, 1586127681148420268, 1586127680154378321)
applications = staff_applications.StaffApplications(
    bot, MAIN_GUILD_ID, APPLICATION_CHANNEL, APPLICATION_ROLES, lambda: artwork.get(MAIN_ART["footer"]))
MAIN_TEAMS = ((1586127681148420268, "Staff"), (1586127673414000754, "High Rank"),
              (1586127646289428480, "Senior High Rank"))
MONOLITH_API = "https://config.monolithtech.cc/api/v1"
_mono_key = os.getenv("MONOLITH_API_KEY", "").strip()
_mono_requests = deque()
_mono_retry = 0.0
_mono_ready = False
_mono_lock = asyncio.Lock()


class MonolithUnavailable(ValueError):
    """A lookup failed. Do not treat a service failure as a missing link."""


def uses_monolith_api(guild):
    return bool(_mono_key) and guild.id == MAIN_GUILD_ID


async def monolith_read(path):
    global _mono_retry
    now = asyncio.get_running_loop().time()
    while _mono_requests and now - _mono_requests[0] >= 60:
        _mono_requests.popleft()
    if now < _mono_retry or len(_mono_requests) >= 29:
        raise MonolithUnavailable("cooldown")
    _mono_requests.append(now)
    # Only send the credential to the fixed Monolith origin, never to Roblox or redirects.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        async with session.get(f"{MONOLITH_API}/{path}", allow_redirects=False,
                               headers={"Authorization": "Bearer " + _mono_key}) as response:
            if response.status == 429:
                delay = response.headers.get("Retry-After", "")
                _mono_retry = now + (max(1, int(delay)) if delay.isdecimal() else 60)
                raise MonolithUnavailable("rate limit")
            if response.status in (401, 403):
                _mono_retry = now + 300
                # Log only documented error names. Never include the body or key.
                reason = "non-JSON refusal"
                if response.content_type == "application/json":
                    detail = await response.json()
                    code = detail.get("error") if isinstance(detail, dict) else None
                    reason = code if isinstance(code, str) and code in {
                        "no_access", "creator_not_admin", "bad_key", "key_paused",
                        "subscription_ended", "server_unavailable", "refused",
                        "too_many_bad_keys", "key_in_address"
                    } else "other JSON refusal"
                elif response.headers.get("cf-mitigated") == "challenge":
                    reason = "Cloudflare challenge"
                raise MonolithUnavailable(f"access denied HTTP {response.status} ({reason})")
            if response.status not in (200, 404):
                raise MonolithUnavailable(f"HTTP {response.status}")
            body = await response.json()
            if not isinstance(body, dict):
                raise MonolithUnavailable("invalid response")
            if (path.startswith("links/") and body.get("ok") is False
                    and body.get("error") == "not_found"):
                return None
            if response.status != 200 or body.get("ok") is not True or not isinstance(body.get("data"), dict):
                raise MonolithUnavailable(f"unexpected response HTTP {response.status}")
            return body["data"]


async def ensure_monolith_key(guild):
    global _mono_ready, _mono_retry
    if not uses_monolith_api(guild):
        raise MonolithUnavailable("wrong server or missing key")
    async with _mono_lock:
        if _mono_ready:
            return
        info = await monolith_read("me")
        server, access = info.get("server"), info.get("access")
        if not isinstance(server, dict) or str(server.get("id")) != str(MAIN_GUILD_ID):
            _mono_retry = asyncio.get_running_loop().time() + 300
            raise MonolithUnavailable("key belongs to another server")
        if not isinstance(access, dict) or access.get("links") not in ("read", "write"):
            _mono_retry = asyncio.get_running_loop().time() + 300
            raise MonolithUnavailable("Account links Read permission missing")
        _mono_ready = True
        logging.info("Monolith API authenticated for main server. Account links read access confirmed")
        acting_as = info.get("acting_as")
        if isinstance(acting_as, dict) and str(acting_as.get("user_id")).isdecimal():
            return int(acting_as["user_id"])


async def api_account(guild, user_id):
    await ensure_monolith_key(guild)
    record = await monolith_read(f"links/{int(user_id)}")
    if record is None:
        return None
    uid = str(record.get("roblox_id"))
    if str(record.get("discord_id")) != str(user_id) or not re.fullmatch(r"[1-9][0-9]{0,18}", uid):
        raise MonolithUnavailable("inconsistent account IDs")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.4)) as session:
            account = await get(session, "users.roblox.com/v1/users/" + uid)
    except (aiohttp.ClientError, TimeoutError) as exc:
        # Monolith already authenticated this Discord-to-Roblox link. A live
        # profile adds display details, but isn't required to confirm the ID.
        if isinstance(exc, aiohttp.ClientResponseError) and exc.status not in (429, 500, 502, 503, 504):
            raise
        username = record.get("roblox_username")
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,20}", username):
            raise MonolithUnavailable("no confirmed username") from exc
        logging.info("Monolith link confirmed without optional Roblox profile data")
        return {"id": int(uid), "name": username, "displayName": username}
    if (not isinstance(account, dict) or str(account.get("id")) != uid
            or not isinstance(account.get("name"), str) or not account["name"]
            or not account.get("displayName") or not account.get("created")):
        raise MonolithUnavailable("invalid Roblox profile")
    return account


def monolith_app(guild):
    # Pin the installed Monolith integration. A bot with the same display name must not qualify.
    if any(r.is_bot_managed() and r.tags.bot_id == MONOLITH_APP_ID for r in guild.roles):
        return MONOLITH_APP_ID
    return None


MONOLITH_PANEL_ID = 1584349466109026415
official_panels = {}


@bot.event
async def on_raw_message_delete(payload):
    if official_panels.get(payload.guild_id, "").endswith(f"/{payload.message_id}"):
        official_panels.pop(payload.guild_id, None)


def is_monolith_panel(message):
    if message.author.id != MONOLITH_APP_ID or not message.author.bot or not message.components:
        return False
    layout = discord.ui.LayoutView.from_message(message, timeout=None)
    return any(isinstance(item, discord.ui.Button) and item.custom_id and not item.disabled
               and (item.label or "").strip().casefold() == "verify with monolith"
               for item in layout.walk_children())


async def monolith_panel_url(guild):
    # Monolith issues member-specific links only to the person who clicks its
    # own interaction. Never forward a signed URL or a per-user token.
    room = verification_channel(guild)
    if not room or not monolith_app(guild):
        raise LinkUnavailable()
    if cfg().florida:
        try:
            message = await room.fetch_message(MONOLITH_PANEL_ID)
            if is_monolith_panel(message):
                return message.jump_url
        except discord.NotFound:
            pass
    # A server can move the official card independently of our own panel.
    rooms = [room]
    if cfg().primary:
        unverified = guild.get_role(cfg().unverified)
        rooms.extend(other for other in guild.text_channels
                     if other.id != room.id and re.sub("[^a-z]", "", other.name.lower()) in ("verify", "verification")
                     and unverified and other.permissions_for(unverified).view_channel
                     and other.permissions_for(unverified).read_message_history)
    for candidate in rooms:
        try:
            async for message in candidate.history(limit=100):
                if is_monolith_panel(message):
                    return message.jump_url
        except discord.Forbidden:
            continue
    raise LinkUnavailable()


async def verification_target(guild):
    # Monolith's links API only reads existing links. The member must invoke
    # Monolith in Discord to receive the one-time URL for their own account.
    try:
        target = await asyncio.wait_for(monolith_panel_url(guild), timeout=2)
        if cfg().primary and is_panel_url(target):
            official_panels[guild.id] = target
        return target
    except (LinkUnavailable, discord.HTTPException, aiohttp.ClientError, TimeoutError):
        official_panels.pop(guild.id, None)
        room = verification_channel(guild)
        if not room or not monolith_app(guild):
            raise LinkUnavailable()
        return f"https://discord.com/channels/{guild.id}/{room.id}"


async def check_monolith(guild):
    if isinstance(guild, discord.Guild):
        try:
            target = await verification_target(guild)
            mode = "official button" if is_panel_url(target) else "channel with /verify"
            logging.info("Monolith verification DM route: %s", mode)
            if cfg().primary:
                room = verification_channel(guild)
                unverified = guild.get_role(cfg().unverified)
                if is_panel_url(target):
                    # Only a Discord message jump URL, never a personal login URL.
                    logging.info("Monolith verification public panel: %s", target)
                    logging.info("Monolith native first, role events=%s audit events=%s",
                                 bot.intents.members, bot.intents.moderation and guild.me.guild_permissions.view_audit_log)
                app_role = next((r for r in guild.roles if r.is_bot_managed()
                                 and r.tags.bot_id == MONOLITH_APP_ID), None)
                verified = guild.get_role(cfg().verified)
                if app_role and verified:
                    logging.info("Monolith app role above Verified: %s", app_role > verified)
                if room and unverified:
                    perms = room.permissions_for(unverified)
                    logging.info("Monolith verification channel: visible=%s commands=%s",
                                 perms.view_channel, perms.use_application_commands)
        except (discord.HTTPException, LinkUnavailable):
            logging.warning("Monolith app or verification channel unavailable")
    if uses_monolith_api(guild):
        try:
            admin = await ensure_monolith_key(guild)
            # Read only the key administrator's link to check the full integration.
            # No account details or credentials are written to logs.
            if admin:
                account = await api_account(guild, admin)
                logging.info("Main Monolith lookup: %s", "Roblox profile confirmed" if account else "no link found")
        except MonolithUnavailable as exc:
            logging.warning("Main Monolith check: %s", exc)
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
            logging.warning("Main Monolith check failed (%s)", type(exc).__name__)
        return
    if not isinstance(guild, discord.Guild) or not guild.me.guild_permissions.view_audit_log:
        return
    try:
        nick = grants = supported = False
        async for event in guild.audit_logs(user=discord.Object(id=MONOLITH_APP_ID), limit=100):
            if event.action == discord.AuditLogAction.member_update:
                value = getattr(event.after, "nick", None)
                if value:
                    nick = True
                    supported |= bool(monolith_username(value))
            if event.action == discord.AuditLogAction.member_role_update:
                grants |= any(r.id == cfg().verified for r in getattr(event.after, "roles", []))
        logging.info("Monolith history: verified grants=%s, nickname updates=%s, format recognized=%s",
                     grants, nick, supported)
    except discord.HTTPException as exc:
        logging.warning("Monolith verification history unavailable: %s", exc.status)


def monolith_username(nickname):
    """Extract the username only from a nickname attributed to Monolith."""
    if not nickname:
        return None
    value = nickname.strip()
    # Support display name plus username, or a plain Roblox username.
    suffix = re.fullmatch(r"[^()\r\n]+? *\(@?([A-Za-z0-9_]{3,20})\)", value)
    if suffix:
        return suffix[1]
    # Also support {roblox.name} and department callsigns.
    name = value.rsplit("|", 1)[-1].strip().removeprefix("@")
    return name if re.fullmatch(r"[A-Za-z0-9_]{3,20}", name) else None


async def linked_account(guild, user_id):
    if uses_monolith_api(guild):
        return await api_account(guild, user_id)
    # Monolith manages the Verified role. Confirm its Discord evidence before syncing.
    # A role or a self-edited nickname alone is not ownership evidence.
    app_id = monolith_app(guild)
    if not app_id or not guild.me.guild_permissions.view_audit_log:
        return None
    member = await guild.fetch_member(user_id)
    if not member.get_role(cfg().verified) or not member.nick:
        logging.debug("Missing Monolith sync: has role=%s, has nickname=%s", bool(member.get_role(cfg().verified)), bool(member.nick))
        return None
    expected = member.nick
    async for event in guild.audit_logs(limit=100, action=discord.AuditLogAction.member_update):
        if getattr(event.target, "id", None) != user_id or not hasattr(event.after, "nick"):
            continue
        if event.after.nick != expected or (member.joined_at and event.created_at < member.joined_at):
            return None
        if event.user_id == bot.user.id and event.reason == "Sync confirmed Roblox username":
            expected = event.before.nick
            continue
        if event.user_id != app_id or not expected:
            return None
        name = monolith_username(expected)
        if not name:
            return None
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as s:
            async with s.post("https://users.roblox.com/v1/usernames/users",
                              json={"usernames":[name], "excludeBannedUsers":False}) as resp:
                resp.raise_for_status()
                results = (await resp.json())["data"]
            if not results or results[0]["name"].casefold() != name.casefold():
                return None
            return await get(s, "users.roblox.com/v1/users/" + str(int(results[0]["id"])))
    return None


VERIFY_WINDOW = 900
verification_jobs = {}


def is_panel_url(url):
    return bool(re.fullmatch(r"https://discord\.com/channels/\d+/\d+/\d+", url))


def panel_in_channel(url, channel_id):
    return is_panel_url(url or "") and url.split("/")[-2] == str(channel_id)


def link_panel(guild, owner, url, status=None):
    ui = discord.ui
    panel = is_panel_url(url)
    instructions = ("Open the Monolith message below and select **Verify with Monolith**."
                    if panel else "Open the verification channel below. Type `/verify`, choose **Monolith** and send the command.")
    label = "Open Monolith Panel" if panel else "Open Verification Channel"
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(
        gallery(art_url(cfg().verification)),
        ui.TextDisplay(dashboard_heading("Verify with Monolith", "verification")),
        ui.TextDisplay(
            f"**{clean(guild.name)}**\n{instructions}\n\n"
            "Use the one-time link Monolith sends you to sign in with Roblox. "
            "I'll send **Confirm Account** here when your profile is linked.\n\n"
            + (status or "If you've finished and haven't received the button, select **Check Status**.")),
        ui.ActionRow(
            ui.Button(label=label, emoji=cfg().icons.get("verification"), url=url),
            ui.Button(label="Check Status", emoji=cfg().icons.get("status"), style=discord.ButtonStyle.secondary,
                      custom_id=f"flmono:retry:{guild.id}:{owner}:0")),
        ui.TextDisplay("-# I'll check for 15 minutes. Keep your link private. Never send anyone your password or sign-in codes."),
        footer()))
    return view


async def send_link_instructions(guild, member):
    url = await verification_target(guild)
    dm = await member.send(view=link_panel(guild, member.id, url), files=art_files(cfg().verification, cfg().footer),
                           allowed_mentions=discord.AllowedMentions.none())
    logging.info("Sent Monolith verification DM using %s", "official card" if is_panel_url(url) else "/verify")
    return dm


async def send_confirmation(guild, member, account, original):
    await member.send(view=confirmation_view(guild, member.id, account),
                      files=art_files(cfg().verification, cfg().footer), nonce=f"verify{original.id}"[-25:],
                      allowed_mentions=discord.AllowedMentions.none())
    # The new DM is the actionable one. Retire the old check button.
    done = discord.ui.LayoutView(timeout=None)
    done.add_item(discord.ui.TextDisplay("Monolith profile found. Check the account details in the confirmation below."))
    try:
        await original.edit(view=done, attachments=[])
    except discord.HTTPException:
        pass


async def wait_for_monolith(guild, member, original, wake):
    pair = (guild.id, member.id)
    age = max(0, (discord.utils.utcnow() - original.created_at).total_seconds())
    end = asyncio.get_running_loop().time() + max(0, VERIFY_WINDOW - age)
    delay = 15 if uses_monolith_api(guild) else 1
    try:
        while not bot.is_closed():
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(wake.wait(), min(delay, remaining))
                wake.clear()
                # The gateway can deliver role and nickname changes before the audit entry.
                await asyncio.sleep(1)
            except asyncio.TimeoutError:
                pass
            if asyncio.get_running_loop().time() >= end:
                break
            delay = min(60, max(10, delay * 2))
            if member.id in verifying:
                continue
            verifying.add(member.id)
            try:
                account = await linked_account(guild, member.id)
                if account:
                    await send_confirmation(guild, member, account, original)
                    return
            except (discord.Forbidden, discord.NotFound):
                return
            except (LinkUnavailable, discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
                logging.warning("Monolith check unavailable: %s", type(exc).__name__)
            finally:
                verifying.discard(member.id)
    finally:
        current = verification_jobs.get(pair)
        if current and current[0] is asyncio.current_task():
            verification_jobs.pop(pair, None)


def start_monolith_watch(guild, member, original):
    pair = (guild.id, member.id)
    previous = verification_jobs.pop(pair, None)
    if previous:
        previous[0].cancel()
    wake = asyncio.Event()
    task = asyncio.create_task(wait_for_monolith(guild, member, original, wake))
    verification_jobs[pair] = (task, wake, original.id)


@bot.event
async def on_member_update(before, after):
    job = verification_jobs.get((after.guild.id, after.id))
    if job and (before.nick != after.nick or before.roles != after.roles):
        job[1].set()
    if main_server(after.guild) and not after.bot and before.roles != after.roles:
        await server_setup.load(after.guild)
        bind(after.guild)
        verified = cfg().verified
        if bool(before.get_role(verified)) != bool(after.get_role(verified)):
            await sync_main_roles(after)


@bot.event
async def on_audit_log_entry_create(entry):
    if entry.user_id == MONOLITH_APP_ID:
        job = verification_jobs.get((entry.guild.id, getattr(entry.target, "id", None)))
        if job:
            job[1].set()
        # Older members may be absent from the gateway member cache.
        if (main_server(entry.guild) and entry.action == discord.AuditLogAction.member_role_update
                and entry.target):
            await server_setup.load(entry.guild)
            bind(entry.guild)
            added = any(r.id == cfg().verified for r in getattr(entry.after, "roles", ()))
            if not added and not any(r.id == cfg().verified for r in getattr(entry.before, "roles", ())):
                return
            try:
                cached = entry.guild.get_member(entry.target.id)
                current = await entry.guild.fetch_member(entry.target.id)
                if current.bot:
                    return
                if not cached:
                    await sync_main_roles(current)
                # The native interaction belongs to Monolith. Only follow up after
                # its verified-role grant and a fresh, matching API lookup.
                if (added and current.get_role(cfg().verified) and not job and uses_monolith_api(entry.guild)
                        and current.id not in verifying):
                    verifying.add(current.id)
                    try:
                        account = await api_account(entry.guild, current.id)
                        if account and (entry.guild.id, current.id) not in verification_jobs:
                            await current.send(view=confirmation_view(entry.guild, current.id, account),
                                               files=art_files(cfg().verification, cfg().footer),
                                               nonce=f"mono{entry.id}", allowed_mentions=discord.AllowedMentions.none())
                    finally:
                        verifying.discard(current.id)
            except (discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
                logging.warning("Monolith confirmation unavailable (%s)", type(exc).__name__)


VERIFY_BANNER = "https://images-ext-1.discordapp.net/external/yQ8Yft-v_tAz82t4ss6RWsFv7Uq8Zf0i1BYJkGTveL4/https/config.monolithtech.cc/api/public/banners/ef3cab21a11a4af4/926f93ab02ee7088732cd2315027fb23733449a0bd36918c3b51366835ab6cef.png?format=webp&quality=lossless"
UNVERIFIED_ID = 1478933852314402887
VERIFIED_ID = 1584350040267161661
VERIFY_START = "flmono:start:v2"
VERIFY_START_IDS = {VERIFY_START, "flmono:start", "flverify:start"}
VERIFY_INFO = "flverify:info"
verifying = set()


def verify_panel(target=None, *, channel_id=None):
    ui = discord.ui
    if cfg().primary and not target:
        target = official_panels.get(MAIN_GUILD_ID)
    view = ui.LayoutView(timeout=None)
    # In #verification the DM button is the only action needed. Always keep both banners.
    if target and is_panel_url(target) and not panel_in_channel(target, channel_id):
        intro = "Open the official Monolith message and press **Verify with Monolith** to receive your personal Roblox sign-in link."
        actions = [ui.Button(label="Open Monolith", emoji=cfg().icons.get("verification"), url=target),
                   ui.Button(label="Send to DMs", style=discord.ButtonStyle.secondary, custom_id=VERIFY_START)]
        intro += " For private instructions and account confirmation, choose **Send to DMs**."
    else:
        intro = "Select **Verify with Monolith** to continue in your DMs. If your Roblox account is already linked, you can confirm it right away."
        actions = [ui.Button(label="Verify with Monolith", emoji=cfg().icons.get("verification"),
                             style=discord.ButtonStyle.secondary, custom_id=VERIFY_START)]
    view.add_item(ui.Container(
        gallery(art_url(cfg().verification)),
        ui.TextDisplay(dashboard_heading("Verify with Monolith", "verification")),
        ui.TextDisplay(intro),
        ui.ActionRow(*actions),
        footer()))
    return view


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def verify(ctx):
    if not ctx.guild.get_role(cfg().verified) or not ctx.guild.get_role(cfg().unverified):
        return await ctx.send("Check the Verified and Unverified roles for this server.", delete_after=10)
    async with panel_lock:
        target = None
        if cfg().primary:
            try:
                target = await verification_target(ctx.guild)
            except LinkUnavailable:
                return await ctx.send("Check Monolith and the verification channel in `!setup`.", delete_after=12)
        view = verify_panel(target, channel_id=ctx.channel.id)
        files = art_files(cfg().verification, cfg().footer)
        if ctx.channel.permissions_for(ctx.me).read_message_history:
            async for msg in ctx.channel.history(limit=100):
                if is_verify_panel(msg, ctx.me.id):
                    await msg.edit(view=view, attachments=files)
                    return
        await ctx.send(view=view, files=files, nonce=str(ctx.message.id))


@verify.error
async def verify_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("Only administrators can post the verification panel.", delete_after=6)
    logging.error("Verification panel failed: %s", type(error).__name__)
    await ctx.send("Check View Channel, Send Messages, Embed Links and Attach Files.", delete_after=10)


def confirmation_view(guild, owner, account):
    ui = discord.ui
    view = ui.LayoutView(timeout=None)
    key = f"{guild.id}:{owner}:{account['id']}"
    label = f"@{clean(account['name'])}"
    if account['displayName'] != account['name']:
        label = f"{clean(account['displayName'])} ({label})"
    linked = f"[{label}](https://www.roblox.com/users/{account['id']}/profile)"
    view.add_item(ui.Container(
        gallery(art_url(cfg().verification)),
        ui.TextDisplay(dashboard_heading("Confirm your Roblox account", "verification")),
        ui.TextDisplay(f"**{clean(guild.name)}**\n{linked} \u00b7 {account['id']}\n\nConfirm only if this is your account. Your server nickname will become **{clean(account['name'])}**. We will never ask for your password or login codes."),
        ui.ActionRow(
            ui.Button(label="Confirm Account", emoji=cfg().icons.get("claim"), style=discord.ButtonStyle.secondary, custom_id=f"flmono:confirm:{key}"),
            ui.Button(label="Not My Account", emoji=cfg().icons.get("close"), style=discord.ButtonStyle.secondary, custom_id=f"flmono:cancel:{key}")),
        footer(),
    ))
    return view


async def begin_verification(i):
    if not i.guild or not i.guild.get_role(cfg().verified):
        return await i.response.send_message("Ask an administrator to set the verification roles in !setup.", ephemeral=True)
    if i.user.id in verifying:
        return await i.response.send_message("Your verification request is already in progress.", ephemeral=True)
    verifying.add(i.user.id)
    try:
        await i.response.send_message("Check your DMs for the next step. You can also use Monolith’s `/verify` in this server to get your personal sign-in link.", ephemeral=True)
        if uses_monolith_api(i.guild):
            try:
                account = await asyncio.wait_for(linked_account(i.guild, i.user.id), timeout=4)
            except (ValueError, aiohttp.ClientError, TimeoutError, KeyError):
                account = None
            if account:
                previous = verification_jobs.pop((i.guild.id, i.user.id), None)
                if previous:
                    previous[0].cancel()
                dm = await i.user.send(view=confirmation_view(i.guild, i.user.id, account),
                                       files=art_files(cfg().verification, cfg().footer),
                                       nonce=f"verify{i.id}"[-25:], allowed_mentions=discord.AllowedMentions.none())
                await status_update(i, f"[Confirm your linked Roblox account in DMs]({dm.jump_url})")
                return
        original = await send_link_instructions(i.guild, i.user)
        start_monolith_watch(i.guild, i.user, original)
        await status_update(i, f"[Open your verification DM]({original.jump_url})")
    except LinkUnavailable:
        await status_update(i, "Run Monolith’s `/verify` in this server to get your one-time link. If the command is missing, contact staff.")
    except discord.Forbidden:
        await status_update(i, "Your DMs are closed. Use Monolith’s `/verify` here, then allow DMs and press **Verify with Monolith** again to confirm.")
    except (LinkUnavailable, discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
        logging.warning("Verification unavailable: %s (code %s)", type(exc).__name__, getattr(exc, "code", None))
        if isinstance(exc, discord.NotFound) and exc.code == 10062:
            return
        await status_update(i, "I couldn't check your Monolith account. Please try again or open an Assistance ticket.")
    finally:
        verifying.discard(i.user.id)


async def apply_verified(member, account):
    guild = member.guild
    verified, unverified = guild.get_role(cfg().verified), guild.get_role(cfg().unverified)
    if not (verified and unverified and guild.me.guild_permissions.manage_roles
            and verified.is_assignable() and unverified.is_assignable()):
        return "Staff need to check Manage Roles and the bot's role position. Please try again once that is fixed."
    if not member.get_role(cfg().verified):
        if not uses_monolith_api(guild):
            return "The Verified role is no longer present. Please complete Monolith verification again."
        # The confirmation handler re-reads the member's live Monolith link and
        # checks its Roblox ID against the private button before reaching here.
        p = verified.permissions
        if (verified.is_default() or p.administrator or p.manage_guild or p.manage_roles
                or p.ban_members or p.kick_members or p.moderate_members):
            return "Staff need to configure a non-moderator Verified role in !setup."
        await member.add_roles(verified, reason="Confirmed Monolith account in DM")
    if cfg().primary:
        if not await sync_main_roles(member, confirmed=True):
            return "Your account was confirmed. Ask staff to check the Member and Unverified role permissions."
    elif member.get_role(cfg().unverified):
        await member.remove_roles(unverified, reason="Confirmed Monolith account in DM")
    if member.nick != account["name"]:
        try:
            await member.edit(nick=account["name"], reason="Sync confirmed Roblox username")
        except discord.HTTPException:
            return "Your account is verified. Discord prevented the nickname change. Ask staff to check Manage Nicknames and role order."
    return f"You're verified in **{clean(guild.name)}** as **{clean(account['name'])}**."


async def monolith_status(guild, user_id):
    if uses_monolith_api(guild):
        return "Monolith hasn’t confirmed your account yet. Finish signing in, then select **Check Status**."
    member = await guild.fetch_member(user_id)
    if not member.get_role(cfg().verified):
        return "**Waiting for Monolith.** Monolith hasn't applied the Verified Member role in this server. Complete the server's Monolith verification and select **Check Status**."
    if member.id == guild.owner_id:
        return "**Verified role found.** Discord does not let bots change the server owner's nickname. Staff can help with verification."
    if not member.nick:
        return "**Verified role found.** Monolith hasn't set a nickname. Ask staff to check Monolith's Manage Nicknames permission and role order."
    return "**Verified role found.** I couldn't confirm a Monolith nickname update yet. Retry after Monolith syncs your Roblox account."


async def verification_notice(i, guild, text):
    try:
        url = await verification_target(guild)
        await i.message.edit(view=link_panel(guild, i.user.id, url, text),
                             attachments=art_files(cfg().verification, cfg().footer),
                             allowed_mentions=discord.AllowedMentions.none())
    except LinkUnavailable:
        await i.user.send("Run Monolith’s `/verify` in the server, then return here and select **Check Status**.")
    except discord.HTTPException as exc:
        logging.warning("Verification notice failed (Discord code %s)", exc.code)


async def confirm_verification(i, key):
    parts = key.split(":")
    if (i.guild or len(parts) != 5 or parts[3] != str(i.user.id)
            or not parts[2].isdigit() or parts[1] not in ("confirm", "cancel", "retry")):
        return await i.response.send_message("Please start verification again in the server.", ephemeral=True)
    guild = bot.get_guild(int(parts[2]))
    if isinstance(guild, discord.Guild):
        await server_setup.load(guild)
    bind(guild)
    # A legacy link card can be refreshed at any age. It never authorizes an account.
    migration = parts[0] == "flverify" and parts[1] == "retry"
    expired = (discord.utils.utcnow() - i.message.created_at).total_seconds() > VERIFY_WINDOW
    if not guild or (expired and not migration):
        return await i.response.send_message("This request expired. Start again from the verification panel.")
    job = verification_jobs.get((guild.id, i.user.id))
    if parts[1] == "retry" and job and job[2] != i.message.id and not migration:
        return await i.response.send_message("Use your most recent verification link.")
    if parts[1] == "cancel":
        result = discord.ui.LayoutView(timeout=None)
        result.add_item(discord.ui.TextDisplay("No changes made. Check your linked account in Monolith before starting again."))
        return await i.response.edit_message(view=result, attachments=[])
    if i.user.id in verifying:
        return await i.response.send_message("Your request is already in progress.")
    verifying.add(i.user.id)
    try:
        try:
            await i.response.defer()
        except discord.HTTPException as exc:
            # During a rolling deployment only the worker that acknowledged
            # the interaction should continue. A stale click is not a failed link.
            logging.warning("Verification interaction acknowledgement failed (Discord code %s)", exc.code)
            return
        if migration:
            url = await verification_target(guild)
            if expired or (job and job[2] != i.message.id):
                retired = discord.ui.LayoutView(timeout=None)
                retired.add_item(discord.ui.TextDisplay("This verification link was replaced. Use the latest Monolith message below."))
                if not job:
                    latest = await send_link_instructions(guild, i.user)
                    start_monolith_watch(guild, i.user, latest)
                await i.message.edit(view=retired, attachments=[])
                return
            current = await i.message.edit(view=link_panel(guild, i.user.id, url),
                                           attachments=art_files(cfg().verification, cfg().footer))
            start_monolith_watch(guild, i.user, current)
            logging.info("Upgraded legacy verification DM to Monolith")
            return
        account = await linked_account(guild, i.user.id)
        if not account:
            return await verification_notice(i, guild, await monolith_status(guild, i.user.id))
        if parts[1] == "retry":
            await send_confirmation(guild, i.user, account, i.message)
            if job:
                job[0].cancel()
            return
        if str(account["id"]) != parts[4]:
            return await i.message.edit(view=confirmation_view(guild, i.user.id, account),
                                        attachments=art_files(cfg().verification, cfg().footer))
        member = await guild.fetch_member(i.user.id)
        text = await apply_verified(member, account)
        result = discord.ui.LayoutView(timeout=None)
        result.add_item(discord.ui.Container(discord.ui.TextDisplay(text)))
        await i.message.edit(view=result, attachments=[])
    except (LinkUnavailable, discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
        logging.warning("Account confirmation failed: %s (code %s)", type(exc).__name__, getattr(exc, "code", getattr(exc,"status", None)))
        await verification_notice(i, guild, "**Status unavailable.** Select Check Status to retry. If this continues, contact Assistance.")
    finally:
        verifying.discard(i.user.id)


WELCOME_CHANNEL = 1584334875987804291
WELCOME_LINES = (
    "Welcome to **Florida State Roleplay**, {who}! You're member **#{count}**.",
    "{who} just arrived in **Florida State Roleplay**! We're now **{count}** members strong.",
    "Say hello to {who}, the newest member of **Florida State Roleplay**! You're **#{count}**.",
    "Glad you're here, {who}! **Florida State Roleplay** just reached **{count}** members.",
    "Make room for {who} on the Florida coast! **Florida State Roleplay** now has **{count}** members.",
    "Give {who} a warm Florida welcome! You're member **#{count}** in **Florida State Roleplay**.",
    "The Sunshine State welcomes {who}! Our **Florida State Roleplay** community is now **{count}** strong.",
    "See you on patrol or around town, {who}! You're member **#{count}** of **Florida State Roleplay**.",
    "{who} just rolled into **Florida State Roleplay**. That brings our community to **{count}** members!",
    "Welcome aboard, {who}! You're the latest of **{count}** members to join **Florida State Roleplay**.",
)
welcome_number = 0


def verification_channel(guild):
    if cfg().verify_channel:
        return guild.get_channel(cfg().verify_channel)
    return next((c for c in guild.text_channels if re.sub("[^a-z]", "", c.name.lower())
                 in ("verify", "verification")), None)


def verification_permissions(room):
    """Keep the slash command composer available. on_message removes normal chat."""
    guild = room.guild
    rules = room.overwrites
    everyone = rules.setdefault(guild.default_role, discord.PermissionOverwrite())
    everyone.update(send_messages=True, use_application_commands=True)
    for rid in (MAIN_UNVERIFIED, MAIN_VERIFIED, MAIN_MEMBER):
        role = guild.get_role(rid)
        if role:
            rules.setdefault(role, discord.PermissionOverwrite()).update(
                send_messages=True, use_application_commands=True)
    # Preserve the media and message permissions both apps need for their panels.
    for app_id in (guild.me.id, MONOLITH_APP_ID):
        role = next((r for r in guild.roles if r.is_bot_managed() and r.tags.bot_id == app_id), None)
        if role and not role.permissions.administrator:
            rules.setdefault(role, discord.PermissionOverwrite()).update(
                send_messages=True, embed_links=True, attach_files=True)
    for target, overwrite in rules.items():
        if target.id in (guild.me.id, MONOLITH_APP_ID) or (
                isinstance(target, discord.Role) and target.is_bot_managed()
                and target.tags.bot_id in (guild.me.id, MONOLITH_APP_ID)):
            continue
        for key in ("send_messages_in_threads", "create_public_threads", "create_private_threads",
                    "use_external_apps", "send_voice_messages", "send_polls", "mention_everyone",
                    "attach_files", "embed_links", "send_tts_messages"):
            if overwrite is everyone or getattr(overwrite, key) is True:
                setattr(overwrite, key, False)
    return rules


verification_room_lock = asyncio.Lock()


async def enforce_verification_room(guild):
    if not main_server(guild):
        return
    async with verification_room_lock:
        try:
            room = await guild.fetch_channel(MAIN_VERIFICATION)
            if not room.permissions_for(guild.me).manage_messages:
                logging.warning("Verification guard needs Manage Messages before enabling the composer")
                return
            rules = verification_permissions(room)
            if rules != room.overwrites:
                await room.edit(overwrites=rules, reason="Reserve #verification for Monolith /verify")
                room = await guild.fetch_channel(MAIN_VERIFICATION)
            monolith = guild.get_member(MONOLITH_APP_ID)
            if not monolith and monolith_app(guild):
                monolith = await guild.fetch_member(MONOLITH_APP_ID)
            if monolith:
                app_perms = room.permissions_for(monolith)
                logging.info("Monolith verification access: view=%s send=%s embeds=%s",
                             app_perms.view_channel, app_perms.send_messages, app_perms.embed_links)
            for role in (guild.default_role, guild.get_role(MAIN_UNVERIFIED),
                         guild.get_role(MAIN_MEMBER), guild.get_role(MAIN_VERIFIED)):
                if not role:
                    continue
                perms = room.permissions_for(role)
                logging.info("Verification guard role=%s visible=%s composer=%s threads=%s commands=%s cleanup=%s",
                             role.id, perms.view_channel, perms.send_messages, perms.send_messages_in_threads,
                             perms.use_application_commands, room.permissions_for(guild.me).manage_messages)
        except discord.HTTPException as exc:
            logging.warning("Verification guard failed (Discord %s)", exc.code)


async def sync_main_roles(member, *, confirmed=False):
    """The Verified role is the access gate. Member alone never proves a link."""
    guild = member.guild
    verified = confirmed or bool(member.get_role(cfg().verified))
    add_id, remove_id = ((MAIN_MEMBER, cfg().unverified) if verified
                         else (cfg().unverified, MAIN_MEMBER))
    add, remove = guild.get_role(add_id), guild.get_role(remove_id)
    if not add or not remove or not guild.me.guild_permissions.manage_roles:
        return False
    permissions = add.permissions
    if (not add.is_assignable() or not remove.is_assignable() or permissions.administrator
            or permissions.manage_roles or permissions.manage_guild or permissions.ban_members
            or permissions.kick_members or permissions.moderate_members):
        logging.warning("Check Tallahassee role permissions and hierarchy before verification")
        return False
    try:
        if not member.get_role(add_id):
            await member.add_roles(add, reason="Sync Monolith verification status")
        if member.get_role(remove_id):
            await member.remove_roles(remove, reason="Sync Monolith verification status")
        return True
    except discord.HTTPException as exc:
        logging.warning("Verification role sync failed (HTTP %s)", exc.status)
        return False


def verifylock_plan(guild, only=None):
    """Deny visibility only to Unverified, preserving every other overwrite."""
    unverified = guild.get_role(cfg().unverified)
    if not unverified:
        return {}
    exempt = {cfg().verify_channel, cfg().welcome, cfg().transcript_channel, cfg().category}
    storage = server_setup.storage(guild)
    if storage:
        exempt.add(storage.id)
    # Handle siblings individually when a synced category contains an exempt channel.
    special_parents = {c.category_id for c in guild.channels if c.id in exempt}
    special_parents.add(cfg().category)
    plan = {}
    for room in ([only] if only else guild.channels):
        if (room.id in exempt or room.id in special_parents or room.category_id == cfg().category
                or (room.category_id and room.category_id not in special_parents and room.permissions_synced)):
            continue
        if room.permissions_for(unverified).view_channel:
            old = room.overwrites_for(unverified).view_channel
            if old is not False:
                plan[str(room.id)] = {str(unverified.id): [old, False]}
    return plan


async def apply_visibility(guild, plan, undo=False):
    failed = set()
    for cid, changes in plan.items():
        room = guild.get_channel(int(cid))
        if not room:
            continue
        for rid, (old, new) in (reversed(changes.items()) if undo else changes.items()):
            role = guild.me if int(rid) == guild.me.id else guild.get_role(int(rid))
            if not role:
                continue
            overwrite = room.overwrites_for(role)
            expected, desired = (new, old) if undo else (old, new)
            if overwrite.view_channel == desired:
                continue
            if overwrite.view_channel != expected:
                failed.add(cid)
                continue
            overwrite.view_channel = desired
            try:
                await room.set_permissions(role, overwrite=None if overwrite.is_empty() else overwrite,
                                           reason="Restore visibility" if undo else "Hide channel from Unverified")
            except discord.HTTPException as exc:
                logging.warning("Verifylock channel %s failed (Discord %s)", cid, exc.code)
                failed.add(cid)
                break
    return failed


async def restore_legacy_visibility(guild):
    # Earlier locks also changed @everyone, Member and Verified. Undo only our
    # own recorded changes, and keep the original Unverified bits for "off".
    data = dict(cfg().data)
    prior = data.get("verifylock", {})
    legacy = {}
    keep = {}
    for cid, changes in prior.items():
        for rid, change in changes.items():
            target = keep if rid == str(MAIN_UNVERIFIED) else legacy
            target.setdefault(cid, {})[rid] = change
    if not legacy:
        return True
    failed = await apply_visibility(guild, legacy, undo=True)
    if failed:
        logging.warning("Verifylock restoration requires review in %d channels", len(failed))
        return False
    data["verifylock"] = keep
    await server_setup.save(guild, data)
    logging.info("Verifylock restored other roles in %d channels", len(legacy))
    return True


@bot.event
async def on_guild_channel_create(channel):
    guild = channel.guild
    if not main_server(guild):
        return
    await server_setup.load(guild)
    bind(guild)
    async with server_setup._locks.setdefault(guild.id, asyncio.Lock()):
        if cfg().locked or "verifylock" not in cfg().data:
            return
        changes = verifylock_plan(guild, channel)
        if changes:
            data = dict(cfg().data)
            data["verifylock"] = {**data["verifylock"], **changes}
            await server_setup.save(guild, data)
            await apply_visibility(guild, changes)


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(administrator=True)
async def verifylock(ctx, *, mode="on"):
    guild = ctx.guild
    mode = mode.strip().lower()
    if not main_server(guild) or mode not in ("on", "off"):
        return await ctx.send("Use `!verifylock` or `!verifylock off` in Tallahassee.", delete_after=12)
    async with server_setup._locks.setdefault(guild.id, asyncio.Lock()):
        if cfg().locked:
            return await ctx.send("Restore access to operations-config before changing verification.", delete_after=15)
        if not await restore_legacy_visibility(guild):
            return await ctx.send("Some previous channel permissions could not be restored. Check the bot's access and retry.", delete_after=30)
        data = dict(cfg().data)
        prior = data.get("verifylock")
        undo = mode == "off"
        if undo and prior is None:
            return await ctx.send("Verification lock is already off.", delete_after=10)
        if not undo:
            roles = [guild.get_role(r) for r in (cfg().verified, cfg().unverified, MAIN_MEMBER)]
            if ((cfg().verified, cfg().unverified) != (MAIN_VERIFIED, MAIN_UNVERIFIED)):
                return await ctx.send("Check Tallahassee's Verified and Unverified roles in `!setup` first.", delete_after=20)
            if (not guild.me.guild_permissions.manage_roles or not bot.intents.members
                    or not all(role and role.is_assignable() for role in roles)):
                return await ctx.send("Check Manage Roles, the bot's role position and Server Members Intent.", delete_after=20)
            room = verification_channel(guild)
            if not room or not (room.permissions_for(roles[1]).view_channel
                                and room.permissions_for(roles[1]).read_message_history):
                return await ctx.send("Give Unverified access to the verification channel and its history first.", delete_after=20)
        plan = prior or {}
        if not undo:
            plan = {cid: dict(changes) for cid, changes in plan.items()}
            for cid, changes in verifylock_plan(guild).items():
                for rid, change in changes.items():
                    plan.setdefault(cid, {}).setdefault(rid, change)
            data["verifylock"] = plan
            if prior != plan:
                await server_setup.save(guild, data)
        failed = await apply_visibility(guild, plan, undo)
        if failed:
            retry = "!verifylock off" if undo else "!verifylock"
            return await ctx.send(f"Could not update {len(failed)} channels. Check permissions and retry `{retry}`. "
                                  "The original visibility settings are saved.", delete_after=45)
        if undo:
            del data["verifylock"]
            await server_setup.save(guild, data)
            return await ctx.send("Verification lock is off. Previous channel visibility restored.", delete_after=15)
        await ctx.send(f"Channels are hidden from Unverified only. {room.mention} remains accessible. "
                       "Use `!verifylock off` to restore visibility.", delete_after=20)


@verifylock.error
async def verifylock_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("Only administrators can change the verification lock.", delete_after=8)
    logging.error("Verifylock failed (%s)", type(getattr(error, "original", error)).__name__)
    await ctx.send("Could not finish changing visibility. Check Manage Roles and private settings access.", delete_after=20)


def is_verify_panel(message, bot_id):
    if message.author.id != bot_id or not message.components:
        return False
    layout = discord.ui.LayoutView.from_message(message, timeout=None)
    return any(getattr(item, "custom_id", None) in VERIFY_START_IDS or
               (isinstance(item, discord.ui.Button) and item.label == "Open Monolith"
                and is_panel_url(item.url or "")) for item in layout.walk_children())


def full_verification_card(message, filenames):
    # Discord represents inline banner uploads in the gallery media, which
    # need not appear in the message's separate list of downloadable files.
    items = message.components[0].to_dict().get("components", [])
    if len(filenames) != 2 or len(items) < 3:
        return False
    for gallery_item, filename in zip((items[0], items[-1]), filenames):
        if gallery_item.get("type") != discord.ComponentType.media_gallery.value:
            return False
        urls = [item.get("media", {}).get("url", "") for item in gallery_item.get("items", [])]
        if not any(unquote(url.split("?")[0]).endswith("/" + filename) for url in urls):
            return False
    return True


async def refresh_main_panels(guild):
    """Upgrade the bot's existing landing cards without posting or pinging anyone."""
    panels = (
        (1584677922487271528, "dashboard", is_dashboard, dashboard_view),
        (1586127742687252490, "assistance", is_assistance_panel, lambda: assistance_view(art_url(cfg().assistance))),
        (cfg().verify_channel, "verification", is_verify_panel, lambda: verify_panel(channel_id=cfg().verify_channel)),
    )
    async with panel_lock:
        for channel_id, slot, matches, render in panels:
            room = guild.get_channel(channel_id)
            sources = (getattr(cfg(), slot), cfg().footer)
            if not room or not room.permissions_for(guild.me).read_message_history:
                logging.warning("Main panel %s channel unavailable", slot)
                continue
            if not all(source in artwork for source in sources):
                logging.warning("Main panel %s waiting for artwork", slot)
                continue
            try:
                async for msg in room.history(limit=100):
                    if msg.webhook_id or not matches(msg, guild.me.id):
                        continue
                    view = render()
                    current = str([item.to_dict() for item in msg.components])
                    expected = str(view.to_components())
                    filenames = [artwork[source][0] for source in sources]
                    menu_ready = slot != "dashboard" or (DASH_MENU in current and all(
                        key in current and label in current for key, label, _ in cfg().options))
                    verify_ready = slot != "verification" or (
                        VERIFY_START in current and "Verify with Monolith" in current
                        and full_verification_card(msg, filenames)
                        and all(button.url in current for button in view.walk_children()
                                if isinstance(button, discord.ui.Button) and button.url))
                    if (menu_ready and verify_ready
                            and all(name in current for name in filenames) and
                            all(str(e.id) in current for e in cfg().icons.values() if str(e.id) in expected)):
                        logging.info("Main panel %s already current", slot)
                    else:
                        result = await msg.edit(view=view, attachments=art_files(*sources),
                                                allowed_mentions=discord.AllowedMentions.none())
                        posted = str([item.to_dict() for item in result.components])
                        complete = (full_verification_card(result, filenames) if slot == "verification"
                                    else all(name in posted for name in filenames))
                        logging.info("Main panel %s updated in place, artwork confirmed=%s", slot, complete)
                        if slot == "dashboard":
                            logging.info("Main panel dashboard options confirmed=%s",
                                         [label for _, label, _ in cfg().options if label in posted])
                    break
                else:
                    logging.info("Main panel %s has no existing post", slot)
            except (discord.HTTPException, ValueError, TypeError) as exc:
                logging.warning("Main panel %s update failed (%s, %s)", slot, type(exc).__name__, getattr(exc, "code", None))


async def refresh_verify_panel(guild):
    room = verification_channel(guild)
    if not room or not room.permissions_for(guild.me).read_message_history:
        return
    try:
        async for msg in room.history(limit=100):
            if msg.author.id != bot.user.id or not msg.components:
                continue
            layout = discord.ui.LayoutView.from_message(msg, timeout=None)
            ids = {getattr(x, "custom_id", None) for x in layout.walk_children()}
            if not ids.intersection(VERIFY_START_IDS):
                continue
            if VERIFY_START not in ids or VERIFY_INFO in ids or any(isinstance(x, discord.ui.Button) and x.custom_id == VERIFY_START
                                         and (x.style != discord.ButtonStyle.secondary or x.label != "Verify with Monolith") for x in layout.walk_children()):
                msg = await msg.edit(view=verify_panel(), attachments=art_files(cfg().verification, cfg().footer))
                layout = discord.ui.LayoutView.from_message(msg, timeout=None)
                logging.info("Updated verification panel, More Info removed: %s",
                             all(getattr(x, "custom_id", None) != VERIFY_INFO for x in layout.walk_children()))
            else:
                logging.info("Verification panel has single action")
    except discord.HTTPException as exc:
        logging.warning("Could not refresh verification panel: %s", exc.status)


def log_transcript_art(message, filename, size, destination):
    parts = message.components[0].to_dict().get("components", [])
    def contains(item, key):
        return key in artwork and item.get("type") == 12 and artwork[key][0] in str(item)
    logging.info("Main panel %s %s transcript=%s footer=%s HTML=%s", destination, filename,
                 bool(parts and contains(parts[0], cfg().transcript)),
                 bool(parts and contains(parts[-1], cfg().footer)),
                 has_transcript(message, filename, size))


def old_transcript(message):
    if message.author.id != bot.user.id or message.webhook_id or len(message.components) != 1:
        return
    parts = message.components[0].to_dict().get("components", [])
    if [p.get("type") for p in parts] != [14, 10, 10, 14, 10, 13, 14]:
        return
    title, summary = parts[1]["content"], parts[2]["content"]
    number = re.match(r"^## Ticket #(\d{6}) ", title)
    owner = re.match(r"^\*\*Opened by\*\*  <@(\d+)>", summary)
    file = next(file_components(message), None)
    if (number and owner and file and file.name == f"ticket-{number[1]}.html"
            and file.media.attachment_id and urlsplit(file.media.url).hostname == "cdn.discordapp.com"):
        return int(owner[1]), title, summary, file


async def restore_transcript_card(message, record, destination):
    owner, title, summary, file = record
    # Nested V2 file components can lack the discord.py connection state.
    # Only fetch a Discord-hosted attachment from this exact channel.
    source = urlsplit(file.media.url)
    if (source.scheme != "https" or source.netloc != "cdn.discordapp.com"
            or source.path != f"/attachments/{message.channel.id}/{file.media.attachment_id}/{file.name}"):
        raise ValueError("Unexpected file location")
    data = await bot.http.get_from_cdn(file.media.url)
    if not data or len(data) != file.size:
        raise ValueError("Incomplete transcript")
    # Use only this message's own file, even when editing a matching DM.
    reason = message.components[0].to_dict()["components"][4]["content"]
    ui = discord.ui
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(
        gallery(art_url(cfg().transcript)),
        ui.TextDisplay(ticket_heading(title.removeprefix("## "), "transcript")),
        ui.TextDisplay(summary), ui.Separator(), ui.TextDisplay(reason),
        ui.File("attachment://" + file.name), footer()))
    files = art_files(cfg().transcript, cfg().footer)
    files.append(discord.File(io.BytesIO(data), filename=file.name))
    result = await message.edit(view=view, attachments=files, allowed_mentions=discord.AllowedMentions.none())
    log_transcript_art(result, file.name, len(data), destination)


async def refresh_recent_transcripts(destination):
    if (not cfg().primary or destination.id != MAIN_TRANSCRIPTS
            or cfg().transcript not in artwork or cfg().footer not in artwork):
        return
    async for message in destination.history(limit=25):
        record = old_transcript(message)
        if not record:
            if message.author.id == bot.user.id:
                for attachment in file_components(message):
                    if attachment.name and re.fullmatch(r"ticket-\d{6}\.html", attachment.name):
                        log_transcript_art(message, attachment.name, attachment.size, "existing")
            continue
        try:
            await restore_transcript_card(message, record, "staff")
            owner, title, summary, file = record
            user = bot.get_user(owner) or await bot.fetch_user(owner)
            room = user.dm_channel or await user.create_dm()
            async for dm in room.history(limit=10, around=message.created_at):
                if abs((dm.created_at - message.created_at).total_seconds()) > 180:
                    continue
                copy = old_transcript(dm)
                if copy and copy[:3] == record[:3] and copy[3].size == file.size:
                    await restore_transcript_card(dm, copy, "DM")
                    break
        except (discord.DiscordException, ValueError, aiohttp.ClientError, TimeoutError) as exc:
            logging.warning("Main panel transcript refresh failed (%s, %s)", type(exc).__name__, getattr(exc, "code", None))


async def refresh_ticket_buttons(guild):
    changed = 0
    for room in guild.text_channels:
        if room.category_id != cfg().category or not ticket_state(room):
            continue
        try:
            async for message in room.history(limit=5, oldest_first=True):
                if message.author.id != bot.user.id or not message.components:
                    continue
                view = discord.ui.LayoutView.from_message(message, timeout=None)
                controls = [item for item in view.walk_children()
                            if isinstance(item, discord.ui.Button)
                            and (item.custom_id or "").startswith(("fsrp:claim:", "fsrp:close:"))]
                if not controls:
                    continue
                edits = {}
                for item in controls:
                    icon = cfg().icons.get(item.custom_id.split(":")[1])
                    if icon and getattr(item.emoji, "id", None) != icon.id:
                        item.emoji = icon
                        edits["view"] = view
                    if item.style != discord.ButtonStyle.secondary:
                        item.style = discord.ButtonStyle.secondary
                        edits["view"] = view
                # Only replace blank artwork slots on tickets opened before the migration.
                # Preserve answers, assignment, profile, and every existing control.
                card = view.children[0]
                if (cfg().primary and isinstance(card, discord.ui.Container)
                        and cfg().opening in artwork and cfg().footer in artwork
                        and isinstance(card.children[0], discord.ui.Separator)
                        and isinstance(card.children[-1], discord.ui.Separator)
                        and not message.attachments):
                    body = card.children[1:-1]
                    card.clear_items()
                    card.add_item(gallery(art_url(cfg().opening)))
                    for item in body:
                        card.add_item(item)
                    card.add_item(footer())
                    edits.update(view=view, attachments=art_files(cfg().opening, cfg().footer))
                if edits:
                    message = await message.edit(**edits, allowed_mentions=discord.AllowedMentions.none())
                    changed += 1
                if cfg().primary:
                    check_ticket_art(room, message)
                break
        except discord.HTTPException as exc:
            logging.warning("Could not update ticket buttons: %s", exc.status)
    logging.info("Main panel updates on %d existing ticket cards", changed)


def check_ticket_art(channel, message):
    parts = message.components[0].to_dict().get("components", [])
    def matches(item, source):
        return (item.get("type") == 12 and source in artwork and
                artwork[source][0] in str(item.get("items", [])))
    logging.info("Main panel ticket #%s assistance=%s footer=%s", str(channel.id)[-6:],
                 bool(parts and matches(parts[0], cfg().opening)),
                 bool(parts and matches(parts[-1], cfg().footer)))


async def welcome_member(member):
    if isinstance(member.guild, discord.Guild):
        await server_setup.load(member.guild)
    bind(member.guild)
    global welcome_number
    channel = member.guild.get_channel(cfg().welcome)
    if member.bot:
        return
    if cfg().primary and ("verifylock" in cfg().data or member.get_role(cfg().verified)):
        await sync_main_roles(member)
    elif cfg().join_role and not member.get_role(cfg().join_role):
        role = member.guild.get_role(cfg().join_role)
        if role and role.is_assignable() and member.guild.me.guild_permissions.manage_roles:
            try:
                await member.add_roles(role, reason="Automatic member role on join")
            except discord.HTTPException as exc:
                logging.warning("Member role assignment failed (HTTP %s)", exc.status)
        else:
            logging.warning("Member role unavailable or above the bot")
    unverified = member.guild.get_role(cfg().unverified)
    if (not cfg().join_role and unverified and unverified.is_assignable() and not member.get_role(cfg().verified)
            and not member.get_role(cfg().unverified)):
        try:
            await member.add_roles(unverified, reason="Joined the server")
        except discord.HTTPException as exc:
            logging.warning("Could not assign the Unverified role: %s", exc.status)
    if channel is None:
        return
    verification = verification_channel(member.guild)
    link = verification.mention if verification else "the verification panel"
    if cfg().greeting:
        text = (cfg().greeting.replace("{who}", member.mention).replace("{server}", cfg().brand)
                .replace("{count}", f"{member.guild.member_count or 0:,}"))
    elif member.guild.member_count:
        lines = WELCOME_LINES if cfg().florida else WELCOME_LINES[:4]
        line = lines[welcome_number % len(lines)]
        welcome_number += 1
        text = line.format(who=member.mention, count=f"{member.guild.member_count:,}").replace("Florida State Roleplay", cfg().brand)
    else:
        text = f"Welcome to **{cfg().brand}**, {member.mention}!"
    wave = cfg().icons.get("wave") or "\U0001f44b"
    joined = int(member.joined_at.timestamp()) if member.joined_at else int(discord.utils.utcnow().timestamp())
    hint = f"\n-# Visit {link} to verify your Roblox account." if cfg().verified and verification else ""
    if cfg().primary and member.guild.id in official_panels:
        hint = f"\n-# [Verify with Monolith]({official_panels[member.guild.id]}) to link your Roblox account."
    try:
        msg = await channel.send(f"{wave} {text}{hint}",
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member], replied_user=False),
            nonce=f"w{(member.id << 32) + joined:x}"[-25:])
        await msg.add_reaction("\U0001f44b")
    except discord.HTTPException as exc:
        logging.warning("Welcome or reaction failed: %s", exc.status)


@bot.event
async def on_member_join(member):
    await welcome_member(member)


reviews = {}


def review_view(member, form, account, review_id):
    ui = discord.ui
    title = form.title
    if account:
        uid = account["id"]
        roblox = (f"[{clean(account['name'])}](https://www.roblox.com/users/{uid}/profile) "
                  f"({uid}) \u00b7 Display name: {clean(account['displayName'])}")
    else:
        roblox = "No confirmed Monolith profile available"
    card = ui.Container(
        ui.TextDisplay(f"### Support Detection: {title}\nGreetings, {member.mention}. We matched your request to **{title}**. Review the details below, then continue if they're correct."),
        ui.Separator(),
        ui.TextDisplay(f"**User Information**\n- **Discord User:** {member.mention} ({member.id})\n- **Roblox User:** {roblox}"),
    )
    reason_index = -1 if form.kind in cfg().data.get("forms", {}) else {"question": 0, "report": 1, "appeal": 2, "purchase": 3}[form.kind]
    for n, (label, field) in enumerate(form.answers):
        if field.value.strip():
            heading = "Ticket Reason" if n == reason_index else label
            card.add_item(ui.TextDisplay(f"**{heading}**\n{clean(field.value)}"))
    card.add_item(ui.Separator())
    card.add_item(ui.ActionRow(ui.Button(label="Create Ticket", emoji=cfg().icons.get("ticket"), style=discord.ButtonStyle.secondary,
                                         custom_id=f"flreview:{review_id}")))
    card.add_item(footer())
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


async def submit_review(i, key):
    review_id = key.partition(":")[2]
    record = reviews.get(review_id)
    pair = (i.guild.id, i.user.id)
    if not record or record[0] != pair:
        return await i.response.send_message("This review has expired or was already used. Open a new form if you still need help.", ephemeral=True)
    if pair in pending:
        return await i.response.send_message("Your ticket is already being created.", ephemeral=True)
    pending.add(pair)
    try:
        await i.response.send_message("Request confirmed. Look for your private channel in the Tickets category.", ephemeral=True)
        reviews.pop(review_id, None)
        await record[1].open(i, record[2])
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as exc:
        logging.warning("Ticket creation failed: %s", type(exc).__name__)
        await status_update(i, "I couldn't create the ticket. Check with a server administrator.")
    finally:
        pending.discard(pair)


class Request(discord.ui.Modal):
    def __init__(self, staff, category, panel, kind="question"):
        title, questions = cfg().forms[kind]
        super().__init__(title=title, timeout=600)
        self.staff, self.category, self.panel = staff, category, panel
        self.kind = kind
        self.answers = []
        for label, limit, required in questions:
            field = discord.ui.TextInput(
                label=label, max_length=limit, required=required,
                placeholder="Do not include card or bank details." if label.startswith("Order ID") else None,
                style=discord.TextStyle.paragraph if limit >= 300 else discord.TextStyle.short)
            self.add_item(field)
            self.answers.append((label, field))

    async def on_submit(self, i):
        bind(i.guild)
        if any(field.required and not field.value.strip() for _, field in self.answers):
            return await i.response.send_message("Complete all required answers. Please try again.", ephemeral=True)
        try:
            account = await asyncio.wait_for(linked_account(i.guild, i.user.id), timeout=1.9)
        except (LinkUnavailable, aiohttp.ClientError, TimeoutError, KeyError, ValueError, discord.HTTPException):
            account = None
        review_id = str(i.id)
        reviews[review_id] = ((i.guild.id, i.user.id), self, account)
        asyncio.get_running_loop().call_later(600, reviews.pop, review_id, None)
        await i.response.send_message(view=review_view(i.user, self, account, review_id),
                                      files=art_files(cfg().footer), ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())

    async def open(self, i, account):
        g = i.guild
        bind(g)
        async def send(text):
            await status_update(i, text)
        if (self.staff, self.category) != (cfg().staff, cfg().category):
            return await send("Ticket routing changed. Please open a new form.")
        role,cat = g.get_role(self.staff),g.get_channel(self.category)
        if not role or role.is_default() or not isinstance(cat,discord.CategoryChannel):
            return await send("Staff need to update this panel.")
        topic = f"fsrp:{i.user.id}:"
        for ch in g.text_channels:
            if (ch.topic or "").startswith(topic):
                return await send(f"You already have a ticket in {ch.mention}.")
        name = account["name"] if account else ""
        result = await account_details(account) if account else None
        if cfg().primary and (cfg().opening not in artwork or cfg().footer not in artwork):
            # A form can arrive while the startup task is restoring the private archive.
            await load_main_artwork(g)
        image = await get_banner(self.panel.channel) if cfg().opening == BANNER_URL else None
        files = art_files(cfg().opening, cfg().footer)
        banner = art_url(cfg().opening)
        if image:
            files.append(discord.File(io.BytesIO(image),filename=BANNER_NAME))
            banner = "attachment://" + BANNER_NAME
        access = discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,attach_files=True)
        perms = {g.default_role:discord.PermissionOverwrite(view_channel=False),role:access,i.user:access,
                 g.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,
                     attach_files=True,embed_links=True,manage_channels=True,manage_roles=True)}
        ch = await g.create_text_channel(ticket_name(self.kind, i.user.name, i.user.id),category=cat,topic=topic+str(role.id),overwrites=perms)
        try:
            view = ticket_view(ch,i.user,role,name,result,self.title,[(label, field.value) for label, field in self.answers],banner)
            opening = await ch.send(files=files, view=view, allowed_mentions=ping_only(role))
        except Exception:
            await ch.delete(reason="Ticket opening failed")
            raise
        if cfg().primary:
            check_ticket_art(ch, opening)
        await check_ping(ch, role)
        await send(f"Your private ticket is ready in {ch.mention}.")

    async def on_error(self,i,error):
        logging.exception("Ticket creation failed")
        await status_update(i, "Could not open the ticket. Ask an admin to check the panel banner and bot permissions.")

@bot.event
async def on_interaction(i):
    if i.type != discord.InteractionType.component or not i.message or i.message.author.id != bot.user.id:
        return
    key = i.data.get("custom_id","")
    if key.startswith(staff_applications.PREFIX):
        return await applications.handle(i, key)
    if key.startswith(("flmono:confirm:", "flmono:cancel:", "flmono:retry:",
                       "flverify:confirm:", "flverify:cancel:", "flverify:retry:")):
        return await confirm_verification(i, key)
    if not i.guild:
        return
    if isinstance(i.guild, discord.Guild):
        await server_setup.load(i.guild)
    bind(i.guild)
    if key.startswith(server_setup.PREFIX):
        return await server_setup.handle(i, key)
    if key in VERIFY_START_IDS:
        await begin_verification(i)
        if key != VERIFY_START:
            try:
                await i.message.edit(view=verify_panel(), attachments=art_files(cfg().verification, cfg().footer))
            except discord.HTTPException as exc:
                logging.warning("Legacy verification post refresh failed: %s", exc.status)
        return
    if key == VERIFY_INFO:
        return await i.response.send_message("Enable direct messages from this server. Choose **Verify with Monolith**, link your Roblox account through Monolith, then confirm the username and profile in your DMs. Never share passwords or login codes. If the wrong profile appears, select **Not My Account**.", ephemeral=True)
    if key.startswith("flreview:"):
        return await submit_review(i, key)
    if key.startswith(PING_PREFIX):
        return await change_notification(i, key)
    if key.startswith(WHITELIST_ACCEPT):
        return await whitelist_action(i, key)
    if key in DASH_MENU_IDS:
        return await select_dashboard(i)
    if not key.startswith(("fsrp:", "flmenu:")) or key.count(":") != 3:
        return
    _,action,rid,target = key.split(":")
    if action == "high":
        return await i.response.send_message("Please use the mailbox icon to open an Assistance ticket.", ephemeral=True)
    if action == "open":
        if not cfg().staff or not cfg().category:
            return await i.response.send_message("Ask an administrator to complete !setup.", ephemeral=True)
        return await i.response.send_message(
            str(cfg().icons.get("wave") or "\U0001f44b") + " What can I help you with today?",
            ephemeral=True, view=category_menu(i.user.id))
    if action == "form":
        if rid not in cfg().forms or target != str(i.user.id):
            return await i.response.send_message("Please select Open to start your own request.", ephemeral=True)
        return await i.response.send_modal(Request(cfg().staff, cfg().category, i.message, rid))
    if not is_staff(i.user):
        return await i.response.send_message("Only staff can claim or close tickets.",ephemeral=True)
    state = ticket_state(i.channel)
    if not state or state[0] != target or rid != str(cfg().staff):
        return await i.response.send_message("This ticket is no longer active.",ephemeral=True)
    if i.channel_id in closing:
        return await i.response.send_message("This ticket is being archived.", ephemeral=True)
    if action == "claim":
        return await claim(i)
    if action in ("close", "confirm") and isinstance(i.channel, discord.TextChannel):
        return await i.response.send_modal(CloseTicket(i.channel_id, target))


def main_server(guild):
    return guild is not None and guild.id == MAIN_GUILD_ID


def default_settings(guild):
    # Snowflakes are unique to a server. Do not inherit Florida's roles or branding elsewhere.
    fl = guild is None or guild.id == FLORIDA_GUILD_ID or bool(guild.get_role(STAFF_ID) or guild.get_channel(CATEGORY_ID)
                               or guild.get_role(VERIFIED_ID))
    primary = main_server(guild)
    fl = fl and not primary
    brand = "Florida State Roleplay" if fl else guild.name[:80]
    images = MAIN_ART if primary else {}
    whitelist_roles = MAIN_WHITELIST_ROLES if primary else WHITELIST_ROLES if fl else set()
    teams = MAIN_TEAMS if primary else TEAMS
    return SimpleNamespace(
        primary=primary, join_role=MAIN_MEMBER if primary else 0,
        team_names=tuple(label for _, label in teams),
        florida=fl, locked=False, brand=brand, greeting="", icons={} if guild else icons, options=DASH_OPTIONS,
        category=MAIN_TICKETS if primary else CATEGORY_ID if fl else 0,
        transcript_channel=MAIN_TRANSCRIPTS if primary else TRANSCRIPT_CHANNEL if fl else 0,
        staff=teams[0][0] if fl or primary else 0, management=teams[1][0] if fl or primary else 0,
        directive=teams[2][0] if fl or primary else 0,
        welcome=MAIN_WELCOME if primary else WELCOME_CHANNEL if fl else 0,
        verify_channel=MAIN_VERIFICATION if primary else 0,
        verified=MAIN_VERIFIED if primary else VERIFIED_ID if fl else 0,
        unverified=MAIN_UNVERIFIED if primary else UNVERIFIED_ID if fl else 0,
        pings=tuple(MAIN_PINGS) if primary else PING_ROLES if fl else (),
        whitelist_roles=whitelist_roles, protected=whitelist_roles | ({MAIN_MEMBER} if primary else set()),
        logo=DASH_LOGO if fl else "📋", mailbox=MAILBOX if fl else "📬",
        title="Support & Assistance", button="Open",
        description="Ask a question, submit a report, appeal a decision, or claim a purchase.",
        dashboard_text=("Review the **Discord Rules** and **In-Game Rules**, check your eligibility for the **Whitelisted Group**, or manage news and session pings under **Notifications**."
                        if primary else "Review the **Discord Rules** and **In-Game Rules**, check your eligibility for the **Whitelisted Group**, or choose your pings under **Notifications**."
                        if fl else "Review the server rules before participating. Use the menu below to get started."),
        forms=FORMS.copy(), slugs=CHANNEL_NAMES.copy(), assistance=BANNER_URL if fl else images.get("assistance"),
        transcript=TRANSCRIPT_TOP if fl else images.get("transcript"), footer=FOOTER if fl else images.get("footer"),
        dashboard=DASHBOARD_TOP if fl else images.get("dashboard"), rules=REGULATIONS_TOP if fl else images.get("rules"),
        verification=VERIFY_BANNER if fl else images.get("verification"),
        notifications=NOTIFICATIONS_TOP if fl else images.get("notifications"))


server_setup.register(bot, default_settings, artwork)
network_bans.register(bot)


@tasks.loop(seconds=60)
async def member_status():
    if not bot.is_ready():
        return
    total = sum(g.member_count or 0 for g in bot.guilds)
    try:
        await bot.change_presence(activity=discord.Activity(
            type=discord.ActivityType.watching, name=f"Over {total:,} Members"))
        if member_status.current_loop == 0:
            logging.info("Watching presence set across %d servers", len(bot.guilds))
    except (discord.DiscordException, OSError, TimeoutError):
        logging.warning("Presence update unavailable. Retrying next minute.")


@bot.event
async def on_guild_join(guild):
    await server_setup.load(guild)
    bind(guild)
    match_icons(guild)
    if main_server(guild):
        logging.info("Main Discord server connected")
        await load_main_artwork(guild)
        check_main_settings(guild)
        await check_monolith(guild)


@bot.event
async def on_guild_remove(guild):
    server_setup.forget(guild.id)



def check_main_settings(guild):
    review_room = guild.get_channel(APPLICATION_CHANNEL)
    review_perms = review_room.permissions_for(guild.me) if review_room else None
    if review_room:
        staff = guild.get_role(MAIN_TEAMS[0][0])
        ranks = [(r.position, r.id, r.name, review_room.permissions_for(r).view_channel)
                 for r in reversed(guild.roles) if not r.managed and
                 ((staff and r >= staff) or "manag" in r.name.casefold()
                  or review_room.permissions_for(r).view_channel)]
        for start in range(0, len(ranks), 7):
            logging.info("Review role audit (position, id, name, access) %r", ranks[start:start+7])
    logging.info("Staff applications DM enabled=%s review ready=%s attachments=%s",
                 bot.intents.dm_messages, bool(applications.room(guild)),
                 bool(review_perms and review_perms.attach_files))
    logging.info("Staff applications channel=%s public=%s send=%s history=%s assignable=%s",
                 type(review_room).__name__,
                 review_room.permissions_for(guild.default_role).view_channel if review_room else None,
                 bool(review_perms and review_perms.send_messages),
                 bool(review_perms and review_perms.read_message_history),
                 [bool(guild.get_role(rid) and guild.get_role(rid).is_assignable()
                       and guild.me.guild_permissions.manage_roles) for rid in APPLICATION_ROLES])
    logging.info("Main roleall registered=%s, verifylock target=%s", bool(bot.get_command("roleall")), cfg().unverified)
    logging.info("Main verifylock registered=%s active=%s", bool(bot.get_command("verifylock")),
                 "verifylock" in cfg().data)
    logging.info("Main whitelist roles found=%d/%d", sum(bool(guild.get_role(r)) for r in cfg().whitelist_roles),
                 len(cfg().whitelist_roles))
    member = guild.get_role(MAIN_MEMBER)
    room = guild.get_channel(MAIN_WELCOME)
    perms = guild.me.guild_permissions
    logging.info("Main server %s: welcome=%s join_role=%s assignable=%s team_roles=%s ticket_access=%s",
                 guild.id, bool(room and room.permissions_for(guild.me).send_messages), bool(member),
                 bool(member and member.is_assignable() and perms.manage_roles),
                 [bool(guild.get_role(rid)) for rid, _ in MAIN_TEAMS], perms.manage_channels and perms.manage_roles)
    logging.info("Main routing: category=%s logs=%s welcome=%s teams=%s", cfg().category,
                 cfg().transcript_channel, cfg().welcome, cfg().teams)
    logging.info("Main commands ready=%s", all(bot.get_command(cmd) for cmd in
                 ("ticketpanel", "dashboard", "verify", "verifylock", "roleall", "say", "escalate", "deescalate",
                  "setup", "globalban", "unglobalban", "adduser", "cmds", "commands", "departments")))
    logging.info("Main ticket category ready=%s, Monolith installed=%s, ban permission=%s",
                 isinstance(guild.get_channel(cfg().category), discord.CategoryChannel),
                 bool(monolith_app(guild)), perms.ban_members)


@bot.event
async def on_ready():
    await asyncio.gather(*(server_setup.load(g) for g in bot.guilds))
    for server in bot.guilds:
        bind(server)
        match_icons(server)
    bind(None)
    if not member_status.is_running():
        member_status.start()
    logging.info("Server setup ready for %d servers; setup and owner commands registered: %s",
                 len(bot.guilds), all(bot.get_command(name) for name in ("setup","globalban","unglobalban")))
    logging.info("Discord connected as %s",bot.user)
    g = bot.get_guild(MAIN_GUILD_ID)
    logging.info("Main Discord server connected=%s, bot application ID=%s", bool(g), bot.user.id)
    bind(g)
    if g:
        check_main_settings(g)
        await enforce_verification_room(g)
        await load_main_artwork(g)
        if "verifylock" in cfg().data and not cfg().locked:
            async with server_setup._locks.setdefault(g.id, asyncio.Lock()):
                try:
                    await restore_legacy_visibility(g)
                except (discord.HTTPException, OSError, ValueError) as exc:
                    logging.warning("Verifylock restoration failed (%s)", type(exc).__name__)
        logging.info("Main notification roles configured=%d", len(cfg().pings))
    await check_monolith(g or discord.Object(id=MAIN_GUILD_ID))
    if g:
        for rid in (cfg().verified, cfg().unverified):
            role = g.get_role(rid)
            logging.info("Verification role %s available: %s, manageable: %s", rid, bool(role), bool(role and role.is_assignable() and g.me.guild_permissions.manage_roles))
        room = g.get_channel(cfg().welcome)
        logging.info("Welcome channel writable: %s, verification channel: %s, join events: %s, nicknames: %s", bool(room and room.permissions_for(g.me).send_messages), bool(verification_channel(g)), bot.intents.members, g.me.guild_permissions.manage_nicknames)
        dest = log_channel(g)
        logging.info("Transcript destination ready: %s", bool(dest))
        if dest:
            logging.info("Transcript visible to everyone: %s", dest.permissions_for(dest.guild.default_role).view_channel)
        else:
            logging.warning("Transcript channel cached: %s", bool(g.get_channel(cfg().transcript_channel)))
            target = g.get_channel(cfg().transcript_channel)
            if target:
                perms = target.permissions_for(g.me)
                logging.warning("Main transcript checks: private=%s view=%s send=%s files=%s embeds=%s",
                                not target.permissions_for(g.default_role).view_channel, perms.view_channel,
                                perms.send_messages, perms.attach_files, perms.embed_links)
    if any(default_settings(server).whitelist_roles for server in bot.guilds):
        await check_whitelist_access()
    if any(default_settings(server).florida for server in bot.guilds):
        await asyncio.gather(get_banner(), load_artwork("verification", VERIFY_BANNER),
                             load_artwork("ticket-footer", FOOTER),
                             load_discord_artwork("notifications", NOTIFICATIONS_TOP, 1585385020166639838),
                             load_discord_artwork("transcript-banner", TRANSCRIPT_TOP, 1586079388225511614),
                             load_artwork("dashboard", DASHBOARD_TOP),
                             load_artwork("discord-regulations", REGULATIONS_TOP))

    if g:
        for rid in cfg().pings:
            role = g.get_role(rid)
            logging.info("Notification role %s (%s) assignable: %s", rid, role.name if role else "missing", can_assign_ping(role))
        await refresh_main_panels(g)
        await refresh_ticket_buttons(g)

    if g and dest and dest.permissions_for(dest.guild.me).read_message_history:
        try:
            await refresh_recent_transcripts(dest)
            async for msg in dest.history(limit=5):
                if msg.author.id != bot.user.id:
                    continue
                for item in file_components(msg):
                    if item.name and item.name.endswith(".html"):
                        logging.info("Recent HTML card recognized: %s (attachment ID: %s)",
                                     has_transcript(msg, item.name, item.size), bool(item.media.attachment_id))
                        return
        except discord.HTTPException as exc:
            logging.warning("Transcript format check unavailable: %s", exc.status)


async def health(request):
    return web.Response(text="ready" if bot.is_ready() else "starting",status=200 if bot.is_ready() else 503)

async def main():
    token = os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or os.getenv("TOKEN")
    if not token:
        raise RuntimeError("Set DISCORD_TOKEN in Render Environment")
    app = web.Application()
    app.router.add_get("/",health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner,"0.0.0.0",int(os.getenv("PORT","10000"))).start()
    # Disconnect promptly when Render retires a worker during a rolling deploy.
    if os.name != "nt":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.create_task(bot.close()))
    try:
        async with bot:
            await bot.login(token)
            flags = bot.application.flags
            if not (flags.gateway_guild_members or flags.gateway_guild_members_limited):
                # Keep commands online if the privileged intent has not been enabled.
                bot._connection._intents.members = False
                logging.warning("Server Members Intent is off. Using Discord system join messages only.")
            await bot.connect()
    finally:
        await runner.cleanup()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())


