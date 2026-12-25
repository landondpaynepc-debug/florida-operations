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

def details(member, name, concern, notes, result):
    e = discord.Embed(title="Florida State Roleplay | Assistance", color=color,
                      description=f"Opened by {member.mention}  |  {member.id}")
    if result:
        u, extra = result
        uid = u["id"]
        e.url = f"https://www.roblox.com/users/{uid}/profile"
        e.add_field(name="Roblox profile", value=f"[{clean(u['displayName'])} (@{clean(u['name'])})]({e.url})")
        e.add_field(name="User ID",value=str(uid))
        created = int(datetime.fromisoformat(u["created"].replace("Z","+00:00")).timestamp())
        e.add_field(name="Joined", value=f"<t:{created}:D>")
        for label,data in zip(("Friends","Followers","Following"),extra[1:]):
            if isinstance(data,dict) and "count" in data:
                e.add_field(name=label,value=str(data["count"]))
        if isinstance(extra[0],dict) and extra[0].get("data"):
            url = extra[0]["data"][0].get("imageUrl")
            if url:
                e.set_thumbnail(url=url)
        if u.get("description"):
            e.add_field(name="Roblox bio",value=clean(u["description"]),inline=False)
        if u.get("isBanned"):
            e.add_field(name="Account status",value="Banned")
    else:
        e.add_field(name="Roblox lookup unavailable", value=clean(name),inline=False)
    e.add_field(name="Concern",value=clean(concern),inline=False)
    e.add_field(name="Additional information",value=clean(notes),inline=False)
    e.set_footer(text="Username supplied by requester | Account ownership unverified")
    return e

def button(label, key, style):
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=label,custom_id=key,style=style))
    return view

async def branded(files, embed):
    if not files:
        return {"embed": embed}
    file = await files[0].to_file(description=None, filename="assistance." + files[0].filename.split(".")[-1])
    banner = discord.Embed().set_image(url="attachment://" + file.filename)
    return {"file": file, "embeds": [banner, embed]}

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
        pass
    except discord.HTTPException as exc:
        logging.warning("Command deletion failed in channel %s (HTTP %s)", message.channel.id, exc.status)
    await bot.invoke(ctx)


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
    image = await get_banner(ctx.channel)
    view = assistance_view()
    if image:
        await ctx.send(file=discord.File(io.BytesIO(image), filename=BANNER_NAME), view=view)
    else:
        await ctx.send(view=assistance_view(BANNER_URL))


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
        ui.TextDisplay("**How can we assist you?**\nChoose a support option below. The button beside each option opens a private ticket form."),
        row("General Support", "Server questions, technical issues, and help getting started.", "\U0001f4d6", "open"),
        ui.Separator(),
        row("High Rank Support", "Staff concerns and requests that need a higher rank.", "\U0001f6e1\ufe0f", "high"),
        ui.TextDisplay("-# Staff can review closed tickets for moderation and support quality.")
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

    def __init__(self,staff,category,panel,high=False):
        self.team = "High Rank Support" if high else "General Support"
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
        embed = details(i.user,name,self.concern.value,self.notes.value,result)
        embed.title = "Florida State Roleplay | " + self.team
        panel = await self.panel.channel.fetch_message(self.panel.id)
        options = await branded(panel.attachments, embed)
        access = discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,attach_files=True)
        perms = {g.default_role:discord.PermissionOverwrite(view_channel=False),role:access,i.user:access,
                 g.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,
                     attach_files=True,embed_links=True,manage_channels=True,manage_roles=True)}
        ch = await g.create_text_channel(f"{self.team.split()[0].lower()}-ticket-{i.user.id}",category=cat,topic=topic+str(role.id),overwrites=perms)
        try:
            await ch.send(**options,view=button("Close Ticket",f"fsrp:close:{role.id}:{i.user.id}",discord.ButtonStyle.danger))
        except discord.HTTPException:
            await ch.delete(reason="Ticket opening failed")
            raise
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
    if action in ("open", "high"):
        return await i.response.send_modal(Request(STAFF_ID,CATEGORY_ID,i.message,action == "high"))
    if not (i.user.guild_permissions.administrator or i.user.get_role(int(rid))):
        return await i.response.send_message("Only staff can close tickets.",ephemeral=True)
    if i.channel.topic != f"fsrp:{target}:{rid}":
        return await i.response.send_message("This ticket is no longer active.",ephemeral=True)
    if action == "close":
        return await i.response.send_message("Remove requester access and retain the channel for staff?",ephemeral=True,
            view=button("Confirm Close",f"fsrp:confirm:{rid}:{target}",discord.ButtonStyle.danger))
    await i.response.defer(ephemeral=True,thinking=True)
    try:
        perms = {k:v for k,v in i.channel.overwrites.items() if k.id != int(target)}
        await i.channel.edit(name=f"closed-{target}",topic=f"closed:{target}:{rid}",overwrites=perms)
        await i.followup.send("Ticket closed.")
    except discord.HTTPException:
        await i.followup.send("Check Manage Channels and Manage Roles permissions.")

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

