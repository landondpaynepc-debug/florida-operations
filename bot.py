import io
import asyncio
import logging
import os
from datetime import datetime
import aiohttp
from aiohttp import web
import discord
from discord.ext import commands

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents, help_command=None,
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

async def lookup(name):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
        async with s.post("https://users.roblox.com/v1/usernames/users",
                          json={"usernames":[name],"excludeBannedUsers":False}) as r:
            r.raise_for_status()
            matches = (await r.json())["data"]
        if not matches:
            return None
        uid = matches[0]["id"]
        user = await get(s, f"users.roblox.com/v1/users/{uid}")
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
        return discord.ui.TextDisplay(f"**Roblox**  {clean(name)}\n-# Profile lookup unavailable")
    user, extra = result
    uid = user["id"]
    joined = int(datetime.fromisoformat(user["created"].replace("Z","+00:00")).timestamp())
    stats = "   ".join(f"{label} **{data['count']:,}**" for label, data in
        zip(("Friends","Followers","Following"), extra[1:]) if isinstance(data,dict) and "count" in data)
    link = f"[{clean(user['displayName'])} (@{clean(user['name'])})](https://www.roblox.com/users/{uid}/profile)"
    text = f"**Roblox**  {link}\nID \u0060{uid}\u0060   \u00b7   Joined <t:{joined}:D>\n{stats}"
    if user.get("isBanned"):
        text += "\n**Account banned**"
    if user.get("description"):
        text += "\n-# " + clean(user["description"]).replace("\n"," ")[:300]
    text += "\n-# Account ownership unverified"
    if isinstance(extra[0],dict) and extra[0].get("data"):
        url = extra[0]["data"][0].get("imageUrl")
        if url:
            return discord.ui.Section(text, accessory=discord.ui.Thumbnail(url))
    return discord.ui.TextDisplay(text)


def ticket_view(ch, member, role, name, result, concern, notes, banner):
    ui = discord.ui
    number = str(ch.id)[-6:]
    opened = int(ch.created_at.timestamp())
    key = f"{role.id}:{member.id}"
    fence = "\u0060" * 3
    def answer(label, value):
        value = value.strip().replace("\u0060", "\u02cb")
        return ui.TextDisplay(f"**{label}**\n{fence}\n{value}\n{fence}")
    card = ui.Container(
        ui.MediaGallery().add_item(media=banner),
        ui.TextDisplay(f"## Assistance \u00b7 #{number}\nThank you for reaching out. A staff member will review your request shortly."),
        ui.Separator(),
        ui.TextDisplay(f"**Opened by**  {member.mention}  \u00b7  \u0060{member.id}\u0060\n**Opened**  <t:{opened}:R>\n**Staff**  {role.mention}"),
        ui.Separator(),
        answer("Inquiry", concern),
    )
    if notes.strip():
        card.add_item(answer("Additional information", notes))
    card.add_item(ui.Separator())
    card.add_item(profile(name, result))
    card.add_item(ui.ActionRow(
        ui.Button(label="Claim",style=discord.ButtonStyle.success,custom_id="fsrp:claim:"+key),
        ui.Button(label="Close",style=discord.ButtonStyle.danger,custom_id="fsrp:close:"+key)))
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


claim_lock = asyncio.Lock()


async def claim(i):
    await i.response.defer(ephemeral=True, thinking=True)
    async with claim_lock:
        message = await i.channel.fetch_message(i.message.id)
        view = discord.ui.LayoutView.from_message(message, timeout=None)
        control = next((item for item in view.walk_children()
                        if getattr(item,"custom_id",None) == i.data["custom_id"]), None)
        if not control or control.disabled:
            return await i.followup.send("A staff member already claimed this ticket.")
        control.disabled = True
        control.label = "Claimed"
        header = view.children[0].children[1]
        header.content = header.content.split("\n")[0] + f"\n**Claimed by**  {i.user.mention}"
        await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        await i.followup.send("You claimed this ticket.")


def button(label, key, style):
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=label,custom_id=key,style=style))
    return view

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return
    ctx = await bot.get_context(message)
    if not ctx.valid:
        return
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
    return member.guild_permissions.administrator or any(member.get_role(rid) for rid, _ in TEAMS)


def ticket_state(channel):
    # Original tickets have only the first three fields and start at Staff.
    parts = (getattr(channel, "topic", None) or "").split(":")
    if (len(parts) not in (3, 5) or parts[0] != "fsrp" or not parts[1].isdigit()
            or parts[2] != str(STAFF_ID)):
        return None
    if len(parts) == 3:
        return parts[1], 0, 0
    if parts[3] not in ("0", "1", "2") or not parts[4].isdigit():
        return None
    return parts[1], int(parts[3]), int(parts[4])


async def route_ticket(ctx, step):
    if not is_staff(ctx.author):
        return await ctx.send("Only staff can change a ticket's support level.", delete_after=8)
    if not isinstance(ctx.channel, discord.TextChannel) or ctx.channel.category_id != CATEGORY_ID:
        return await ctx.send("Use this command inside an active Assistance ticket.", delete_after=8)
    async with route_lock:
        try:
            channel = await ctx.guild.fetch_channel(ctx.channel.id)
            state = ticket_state(channel)
            if not state or channel.category_id != CATEGORY_ID:
                return await ctx.send("This channel is not an active Assistance ticket.", delete_after=8)
            owner, level, last_command = state
            if ctx.message.id <= last_command:
                return
            new_level = level + step
            if not 0 <= new_level < len(TEAMS):
                return await ctx.send(f"This ticket is already at the **{TEAMS[level][1]}** level.", delete_after=8)
            role_id, name = TEAMS[new_level]
            role = ctx.guild.get_role(role_id)
            if not role or role.is_default() or role.managed:
                return await ctx.send(f"Unable to find the **{name}** role. The ticket level hasn't changed.")

            # Keep Staff and the requester in the conversation. Remove the departing
            # team's ticket-specific access when stepping back down.
            overwrites = channel.overwrites
            if step < 0:
                previous = ctx.guild.get_role(TEAMS[level][0])
                if previous:
                    overwrites.pop(previous, None)
            overwrites[role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
            topic = f"fsrp:{owner}:{STAFF_ID}:{new_level}:{ctx.message.id}"
            updated = await channel.edit(topic=topic, overwrites=overwrites,
                                         reason=f"Ticket routed to {name} by {ctx.author.id}")
        except discord.HTTPException:
            logging.exception("Ticket routing failed in %s", ctx.channel.id)
            return await ctx.send("Could not update this ticket. Check Manage Channels and Manage Roles.")
        verb = "Escalated" if step > 0 else "De-escalated"
        try:
            await updated.send(f"**{verb} to {name}**  \u00b7  {role.mention}\n-# Requested by {ctx.author.mention}",
                               allowed_mentions=ping_only(role), nonce=str(ctx.message.id))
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
    staff = ctx.guild.get_role(STAFF_ID)
    category = ctx.guild.get_channel(CATEGORY_ID)
    if not isinstance(category, discord.CategoryChannel):
        return await ctx.send(f"I cannot find ticket category {CATEGORY_ID}. Check the category ID and my access.")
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
            and any(item.get("content", "").startswith("**How can we assist you?**") for item in items)
            and any(item.get("accessory", {}).get("custom_id") == f"fsrp:open:{STAFF_ID}:{CATEGORY_ID}"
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

    image = await get_banner(ctx.channel)
    view = assistance_view() if image else assistance_view(BANNER_URL)
    def banner_file():
        return discord.File(io.BytesIO(image), filename=BANNER_NAME)

    # Keep the pinned panel if present, otherwise refresh the newest one.
    panels.sort(key=lambda msg: msg.pinned, reverse=True)
    while panels:
        current = panels.pop(0)
        try:
            await current.edit(view=view, attachments=[banner_file()] if image else [])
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
    options = {"file": banner_file()} if image else {}
    await ctx.send(view=view, nonce=str(ctx.message.id), **options)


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


def assistance_view(url="attachment://" + BANNER_NAME):
    ui = discord.ui
    def row(title, body, emoji, action):
        control = ui.Button(style=discord.ButtonStyle.secondary, emoji=emoji,
                            custom_id=f"fsrp:{action}:{STAFF_ID}:{CATEGORY_ID}")
        return ui.Section(f"**{title}**\n{body}", accessory=control)

    card = ui.Container(
        ui.MediaGallery().add_item(media=url),
        ui.Separator(),
        ui.TextDisplay("**How can we assist you?**\nHave a question or need help with a server issue? Open a private ticket with the Florida State Roleplay staff team."),
        row("Assistance", "Select the mailbox icon and enter your Roblox username and a brief description of your concern.", "<:whitemailbox:1585424067714883594>", "open"),
        ui.TextDisplay("-# Closing a ticket permanently deletes the channel and its messages.")
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(card)
    return view

@ticketpanel.error
async def panel_error(ctx,error):
    if isinstance(error,commands.MissingPermissions):
        return await ctx.send("Only administrators can post this panel.")
    if isinstance(error,commands.UserInputError):
        return await ctx.send("Use !ticketpanel.")
    logging.error("Panel failure: %s",error)
    await ctx.send("Could not post the panel. Check my channel and attachment permissions.")

class Request(discord.ui.Modal,title="Florida State Roleplay | Assistance"):
    username = discord.ui.TextInput(label="What's your Roblox username?",max_length=20,min_length=3)
    concern = discord.ui.TextInput(label="What is your concern?",style=discord.TextStyle.paragraph,max_length=512)
    notes = discord.ui.TextInput(label="Is there anything else we need to know?",required=False,
                                 style=discord.TextStyle.paragraph,max_length=512)

    def __init__(self,staff,category,panel):
        self.team = "Assistance"
        super().__init__(title=self.team)
        self.staff,self.category,self.panel = staff,category,panel

    async def on_submit(self,i):
        await i.response.defer(ephemeral=True,thinking=True)
        key = (i.guild.id,i.user.id)
        if key in pending:
            return await i.followup.send("Your request is already being processed.")
        pending.add(key)
        try:
            await self.open(i)
        finally:
            pending.discard(key)

    async def open(self,i):
        g = i.guild
        send = i.followup.send
        role,cat = g.get_role(self.staff),g.get_channel(self.category)
        if not role or role.is_default() or not isinstance(cat,discord.CategoryChannel):
            return await send("Staff need to update this panel.")
        topic = f"fsrp:{i.user.id}:"
        for ch in g.text_channels:
            if (ch.topic or "").startswith(topic):
                return await send(f"You already have a ticket in {ch.mention}.")
        name = self.username.value.strip().lstrip("@")
        if not name or not self.concern.value.strip():
            return await send("Enter your username and concern. Please try again.")
        try:
            result = await lookup(name)
            if result is None:
                return await send("Username not found. Try again with your Roblox username instead of your display name.")
        except (aiohttp.ClientError,TimeoutError,ValueError,KeyError):
            result = None
        image = await get_banner(self.panel.channel)
        options = {}
        banner = BANNER_URL
        if image:
            options["file"] = discord.File(io.BytesIO(image),filename=BANNER_NAME)
            banner = "attachment://" + BANNER_NAME
        access = discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,attach_files=True)
        perms = {g.default_role:discord.PermissionOverwrite(view_channel=False),role:access,i.user:access,
                 g.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,
                     attach_files=True,embed_links=True,manage_channels=True,manage_roles=True)}
        ch = await g.create_text_channel(f"{self.team.split()[0].lower()}-ticket-{i.user.id}",category=cat,topic=topic+str(role.id),overwrites=perms)
        try:
            view = ticket_view(ch,i.user,role,name,result,self.concern.value,self.notes.value,banner)
            await ch.send(**options, view=view, allowed_mentions=ping_only(role))
        except Exception:
            await ch.delete(reason="Ticket opening failed")
            raise
        await check_ping(ch, role)
        await send(f"Your private ticket is ready in {ch.mention}.")

    async def on_error(self,i,error):
        logging.exception("Ticket creation failed")
        await i.followup.send("Could not open the ticket. Ask an admin to check the panel banner and bot permissions.",ephemeral=True)

@bot.event
async def on_interaction(i):
    if i.type != discord.InteractionType.component or not i.guild or i.message.author.id != bot.user.id:
        return
    key = i.data.get("custom_id","")
    if not key.startswith("fsrp:"):
        return
    _,action,rid,target = key.split(":")
    if action == "high":
        return await i.response.send_message("Please use the mailbox icon to open an Assistance ticket.", ephemeral=True)
    if action == "open":
        return await i.response.send_modal(Request(STAFF_ID,CATEGORY_ID,i.message))
    if not is_staff(i.user):
        return await i.response.send_message("Only staff can claim or close tickets.",ephemeral=True)
    state = ticket_state(i.channel)
    if not state or state[0] != target or rid != str(STAFF_ID):
        return await i.response.send_message("This ticket is no longer active.",ephemeral=True)
    if action == "claim":
        return await claim(i)
    if action == "close":
        return await i.response.send_message("Permanently delete this ticket and all its messages? This cannot be undone.",ephemeral=True,
            view=button("Close & Delete",f"fsrp:confirm:{rid}:{target}",discord.ButtonStyle.danger))
    if action != "confirm" or not isinstance(i.channel, discord.TextChannel):
        return
    await i.response.defer()
    try:
        await i.channel.delete(reason=f"Assistance ticket closed by staff member {i.user.id}")
    except discord.NotFound:
        return
    except discord.HTTPException:
        await i.followup.send("Ticket deletion failed. Check my Manage Channels permission and try again.", ephemeral=True)

@bot.event
async def on_ready():
    logging.info("Discord connected as %s",bot.user)
    await get_banner()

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
    async with bot:
        await bot.start(token)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())

