"""Florida staff applications. The bot-authored cards retain drafts and review state."""
import asyncio
import io
import logging
import re

import discord
from discord import ui

PREFIX = "fsapp:1:"
NONE = discord.AllowedMentions.none()
MIN_SENTENCES = (2, 2, 1, 2, 2, 2, 2, 2)
# These are the management section's ranks in Florida, not similarly named
# ranks in other sections or higher-placed utility and quarantine roles.
MANAGEMENT_ROLE = 1586127656662073464
REVIEW_ROLES = (
    MANAGEMENT_ROLE,
    1586127654535299074,  # Senior
    1586127652584955936,  # Trial
    1586127650987188354,  # Lead
    1586127646289428480,  # Ownership
)


def can_review(member, guild, channel):
    return (not member.bot and channel.permissions_for(member).view_channel
            and (member.id == guild.owner_id or any(member.get_role(rid) for rid in REVIEW_ROLES)))


def sentence_count(text):
    """Count punctuated sentences, ignoring common abbreviations and punctuation-only filler."""
    text = re.sub(r"\b(?:e\.g|i\.e|Mr|Ms|Mrs|Dr|Sr|Jr|St|vs)\.(?=\s+\w)", "", text, flags=re.I)
    text = re.sub(r"\b(?:[a-z]\.){2,}(?=\s+[a-z])", "abbreviation", text)
    count = 0
    start = 0
    for end in re.finditer(r"""[.!?…]+["'”’)\]]*(?=\s|$)""", text):
        words = re.findall(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*|\d+", text[start:end.start()])
        if len(words) >= 2 and any(w[0].isalpha() for w in words):
            count += 1
        start = end.end()
    return count


def short_answers(answers):
    return [i for i, value in sorted(answers.items()) if sentence_count(value) < MIN_SENTENCES[i]]


SCENARIOS = (
    "A friend is reported for RDM. How do you keep the review fair?",
    "Two players give conflicting accounts of a crash. What evidence would you check?",
    "A player accuses a moderator of abusing commands. How would you handle the report?",
    "A driver says lag caused a collision. What would you check before ruling on VDM?",
)
COMMUNICATION = (
    "A new player keeps breaking roleplay. What would you say to them?",
    "A player disputes a warning in public chat. Write your first response.",
    "Two players start arguing in voice chat during a scene. How would you calm them down?",
    "A frustrated player asks why their scene was stopped. How would you explain it?",
)


def questions(seed):
    return (
        "Why do you want to join the Florida State Roleplay staff team?",
        "What experience or skills would you bring to the team?",
        "When can you usually help with sessions? Include your time zone.",
        "Describe a time you took responsibility for a mistake. What changed afterward?",
        "Give an ER:LC example of random deathmatch and explain why it breaks the rules.",
        "How would you handle a report that needs a higher rank?",
        SCENARIOS[seed % len(SCENARIOS)],
        COMMUNICATION[(seed // len(SCENARIOS)) % len(COMMUNICATION)],
    )


def button(label, owner, seed, action):
    return ui.Button(label=label, style=discord.ButtonStyle.secondary,
                     custom_id=f"{PREFIX}{owner}:{seed}:{action}")


def controls(msg):
    return [item["custom_id"] for card in msg.components
            for row in card.to_dict().get("components", []) if row.get("type") == 1
            for item in row["components"] if item.get("custom_id", "").startswith(PREFIX)]


def read_answers(msg):
    # Each answer has its own fixed text component, so user text cannot create fields.
    result = {}
    for part in msg.components[0].to_dict().get("components", []):
        index = part.get("id", 0) - 500
        if part.get("type") == 10 and 0 <= index < 8:
            result[index] = part["content"].split("\n```\n", 1)[1].removesuffix("\n```")
    return result


def add_answers(card, seed, answers):
    for n, prompt in enumerate(questions(seed)):
        if n in answers:
            card.add_item(ui.TextDisplay(f"**{n+1}. {prompt}**\n```\n{answers[n]}\n```", id=500+n))


def draft(owner, seed, answers):
    card = ui.Container(ui.TextDisplay("## Florida State Roleplay · Staff Application"))
    if not answers:
        card.add_item(ui.TextDisplay(
            "Answer eight questions in two forms. Write **at least two complete sentences per answer**. "
            "Availability needs **one sentence**. End each sentence with a period, question mark or exclamation point.\n\n"
            "**1 · About you**\nMotivation, experience, availability and teamwork.\n"
            "**2 · Staff scenarios**\nServer rules, handling reports and speaking with players."))
        card.add_item(ui.Separator())
        card.add_item(ui.TextDisplay("-# Keep personal details, passwords and contact information out of your answers."))
        actions = [button("Start Application", owner, seed, "first")]
    else:
        short = short_answers(answers)
        complete = len(answers) == 8
        if short:
            numbers = ", ".join(str(n + 1) for n in short)
            heading = (f"**Draft saved · Revise {numbers}**\n"
                       "Write at least two complete sentences per answer, or one for availability. "
                       "End each with . ! or ?")
        elif complete:
            heading = "**8 of 8 · Review your answers**\nSelect Submit to share these answers with the review team."
        else:
            heading = "**4 of 8 · About you saved**\nContinue to the staff scenarios."
        card.add_item(ui.TextDisplay(heading))
        card.add_item(ui.Separator())
        add_answers(card, seed, answers)
        actions = [button("Edit About You", owner, seed, "first")]
        if complete or not short:
            actions.append(button("Edit Scenarios" if complete else "Continue", owner, seed, "second"))
        if complete and not short:
            actions.append(button("Submit", owner, seed, "submit"))
    card.add_item(ui.ActionRow(*actions, button("Cancel", owner, seed, "cancel")))
    return card


def review(owner, seed, answers, decision=None, reviewer=None):
    heading = "## Staff Application" if decision else f"## Staff Application\n<@&{MANAGEMENT_ROLE}>"
    card = ui.Container(ui.TextDisplay(heading),
                        ui.TextDisplay(f"**Applicant**  <@{owner}> · `{owner}`\n**Reference**  `{seed}`"),
                        ui.Separator())
    add_answers(card, seed, answers)
    card.add_item(ui.Separator())
    if decision:
        card.add_item(ui.TextDisplay(f"**{decision}** by <@{reviewer}> · <t:{int(discord.utils.utcnow().timestamp())}:f>"))
    else:
        card.add_item(ui.TextDisplay("-# Accept assigns all three staff roles. The applicant will receive your decision by DM."))
        card.add_item(ui.ActionRow(button("Accept", owner, seed, "accept"), button("Decline", owner, seed, "decline")))
    return card


class ApplicationForm(ui.Modal):
    def __init__(self, service, owner, seed, first, message_id, key, answers):
        super().__init__(title="1 of 2 · About You" if first else "2 of 2 · Staff Scenarios", timeout=900)
        self.service, self.owner, self.seed = service, owner, seed
        self.message_id, self.key = message_id, key
        self.inputs = {}
        topics = ("Motivation", "Experience", "Availability", "Accountability",
                  "Server rules", "Escalation", "Fair judgment", "Communication")
        for n in range(0, 4) if first else range(4, 8):
            field = ui.TextInput(style=discord.TextStyle.paragraph, max_length=320,
                                 required=True, default=answers.get(n))
            minimum = "1+ sentence" if MIN_SENTENCES[n] == 1 else "2+ sentences"
            self.add_item(ui.Label(text=f"{n+1}. {topics[n]} · {minimum}",
                                   description=questions(seed)[n], component=field))
            self.inputs[n] = field

    async def on_submit(self, interaction):
        if interaction.guild or interaction.user.id != self.owner:
            return await interaction.response.send_message("Use your own application in DMs.", ephemeral=True)
        values = {n: field.value.strip().replace("`", "’") for n, field in self.inputs.items()}
        if not all(values.values()):
            return await interaction.response.send_message("Please answer each question before continuing.", ephemeral=True)
        await interaction.response.defer()
        await self.service.update_draft(interaction, self.message_id, self.key, self.owner, self.seed, values)

    async def on_error(self, interaction, error):
        logging.warning("Application form failed (%s)", type(error).__name__)
        await self.service.notice(interaction, "I couldn't save that form. Open it again from your application.")


class StaffApplications:
    def __init__(self, bot, guild_id, channel_id, roles, footer):
        self.bot, self.guild_id, self.channel_id = bot, guild_id, channel_id
        self.roles, self.footer = roles, footer
        self.locks = [asyncio.Lock() for _ in range(32)]

    def payload(self, card, editing=False):
        files = []
        image = self.footer()
        if image:
            name, data = image
            card.add_item(ui.MediaGallery().add_item(media="attachment://" + name))
            files.append(discord.File(io.BytesIO(data), filename=name))
        view = ui.LayoutView(timeout=None)
        view.add_item(card)
        return {"view": view, "allowed_mentions": NONE, ("attachments" if editing else "files"): files}

    def note(self, title, text, editing=False):
        return self.payload(ui.Container(ui.TextDisplay("## " + title), ui.TextDisplay(text)), editing)

    def room(self, guild):
        channel = guild.get_channel(self.channel_id) if guild else None
        if not isinstance(channel, discord.TextChannel) or channel.permissions_for(guild.default_role).view_channel:
            return None
        perms = channel.permissions_for(guild.me)
        if perms.view_channel and perms.send_messages and perms.read_message_history:
            return channel

    async def ensure_review_access(self, guild):
        """Give only the designated ranks access to this guild's private review channel."""
        if guild.id != self.guild_id or not self.room(guild):
            return
        try:
            room = await guild.fetch_channel(self.channel_id)
            if room.permissions_for(guild.default_role).view_channel:
                logging.warning("Staff application review channel is public. Skipped permission changes.")
                return
            for rid in REVIEW_ROLES:
                role = guild.get_role(rid)
                if not role or role.managed or role.is_default():
                    logging.warning("Staff application review role unavailable: %s", rid)
                    continue
                perms = room.permissions_for(role)
                if perms.view_channel and perms.read_message_history:
                    continue
                overwrite = room.overwrites_for(role)
                overwrite.update(view_channel=True, read_message_history=True)
                try:
                    await room.set_permissions(role, overwrite=overwrite,
                                               reason="Management staff application review access")
                except discord.HTTPException as exc:
                    logging.warning("Staff application access failed for %s (Discord %s)", rid, exc.code)
            room = await guild.fetch_channel(self.channel_id)
            ready = []
            for rid in REVIEW_ROLES:
                role = guild.get_role(rid)
                if role:
                    perms = room.permissions_for(role)
                    if perms.view_channel and perms.read_message_history:
                        ready.append(rid)
            logging.info("Staff application review access confirmed %d/%d, public=%s",
                         len(ready), len(REVIEW_ROLES), room.permissions_for(guild.default_role).view_channel)
            team = guild.get_role(MANAGEMENT_ROLE)
            logging.info("Staff application Management ping ready=%s",
                         bool(team and MANAGEMENT_ROLE in ready and
                              (team.mentionable or room.permissions_for(guild.me).mention_everyone)))
        except discord.HTTPException as exc:
            logging.warning("Staff application review permission check failed (Discord %s)", exc.code)

    async def notice(self, i, text):
        if i.response.is_done():
            return await i.followup.send(text, ephemeral=True, allowed_mentions=NONE)
        await i.response.send_message(text, ephemeral=True, allowed_mentions=NONE)

    async def begin(self, message):
        guild = self.bot.get_guild(self.guild_id)
        owner = message.author.id
        if not self.room(guild):
            return await message.channel.send("Staff applications are temporarily unavailable. Please try again later.")
        try:
            await guild.fetch_member(owner)
        except discord.NotFound:
            return await message.channel.send("Join Florida State Roleplay before applying for staff.")
        except discord.HTTPException:
            return await message.channel.send("I couldn't check your membership. Please try again.")
        async with self.locks[owner % len(self.locks)]:
            async for prior in message.channel.history(limit=20):
                if prior.author.id == self.bot.user.id and any(
                        key.startswith(f"{PREFIX}{owner}:") for key in controls(prior)):
                    return await message.channel.send(f"[Continue your staff application]({prior.jump_url})",
                                                      allowed_mentions=NONE, nonce=str(message.id))
            await message.channel.send(**self.payload(draft(owner, message.id, {})), nonce=str(message.id))

    async def handle(self, i, key):
        match = re.fullmatch(PREFIX + r"(\d+):(\d+):(first|second|submit|cancel|accept|decline)", key)
        if not match or i.message.author.id != self.bot.user.id or key not in controls(i.message):
            return await self.notice(i, "This application has already changed.")
        owner, seed, action = int(match[1]), int(match[2]), match[3]
        try:
            if action in ("accept", "decline"):
                return await self.decide(i, key, owner, seed, action)
            if i.guild or i.user.id != owner:
                return await self.notice(i, "Use your own application in DMs.")
            if action in ("first", "second"):
                return await i.response.send_modal(ApplicationForm(
                    self, owner, seed, action == "first", i.message.id, key, read_answers(i.message)))
            await i.response.defer()
            await self.update_draft(i, i.message.id, key, owner, seed, None)
        except (discord.HTTPException, TimeoutError, ValueError, IndexError) as exc:
            logging.warning("Staff application action %s failed (%s)", action, type(exc).__name__)
            await self.notice(i, "I couldn't complete that action. Check the latest application card and try again.")

    async def update_draft(self, i, message_id, key, owner, seed, values):
        async with self.locks[owner % len(self.locks)]:
            msg = await i.channel.fetch_message(message_id)
            if msg.author.id != self.bot.user.id or key not in controls(msg):
                return await self.notice(i, "That application is no longer active.")
            if key.endswith(":cancel"):
                return await msg.edit(**self.note("Application cancelled", "DM me `apply` to start again.", True))
            answers = read_answers(msg)
            if values is not None or short_answers(answers):
                answers.update(values or {})
                return await msg.edit(**self.payload(draft(owner, seed, answers), True))
            if len(answers) != 8 or not key.endswith(":submit"):
                return await self.notice(i, "Complete both forms before submitting.")
            guild = self.bot.get_guild(self.guild_id)
            room = self.room(guild)
            if not room:
                return await self.notice(i, "The private review channel is unavailable. Your draft is saved.")
            try:
                await guild.fetch_member(owner)
            except discord.NotFound:
                return await self.notice(i, "You must be in Florida State Roleplay to submit.")
            # Recover from a failed DM edit after a successful review-channel send.
            reference = f"**Reference**  `{seed}`"
            async for old in room.history(limit=100):
                if old.author.id == self.bot.user.id and any(
                    item.get("content", "").endswith(reference)
                    for component in old.components for item in component.to_dict().get("components", [])
                ):
                    break
            else:
                team = guild.get_role(MANAGEMENT_ROLE)
                if not team or team.is_default() or team.managed:
                    return await self.notice(i, "The Management role is unavailable. Your draft is saved.")
                post = self.payload(review(owner, seed, answers))
                post["allowed_mentions"] = discord.AllowedMentions(
                    roles=[team], users=False, everyone=False, replied_user=False)
                receipt = await room.send(**post, nonce=f"app{seed}")
                if team not in receipt.role_mentions:
                    logging.warning("Staff application posted without a confirmed Management mention")
            await msg.edit(**self.note("Application submitted",
                           f"Your application is with the Florida State Roleplay review team. "
                           f"I’ll DM you when a decision is made.\n-# Reference `{seed}`", True))

    async def decide(self, i, key, owner, seed, action):
        if (i.guild_id != self.guild_id or i.channel_id != self.channel_id
                or not self.room(i.guild) or not can_review(i.user, i.guild, i.channel)):
            return await self.notice(i, "Only Management and Ownership can review applications in this channel.")
        await i.response.defer(ephemeral=True, thinking=True)
        async with self.locks[owner % len(self.locks)]:
            reviewer = await i.guild.fetch_member(i.user.id)
            if not can_review(reviewer, i.guild, i.channel):
                return await self.notice(i, "You no longer have permission to review applications.")
            msg = await i.channel.fetch_message(i.message.id)
            if msg.author.id != self.bot.user.id or key not in controls(msg):
                return await self.notice(i, "Another reviewer has already handled this application.")
            answers = read_answers(msg)
            if len(answers) != 8:
                return await self.notice(i, "The application is incomplete. No decision was recorded.")
            accepted = action == "accept"
            if accepted:
                try:
                    member = await i.guild.fetch_member(owner)
                except discord.NotFound:
                    return await self.notice(i, "The applicant has left the server. No roles were assigned.")
                roles = [i.guild.get_role(rid) for rid in self.roles]
                if (not i.guild.me.guild_permissions.manage_roles or
                        not all(role and role.is_assignable() for role in roles)):
                    return await self.notice(i, "Check Manage Roles and the position of all three roles. The application is still pending.")
                missing = [role for role in roles if not member.get_role(role.id)]
                if missing:
                    # Use a freshly fetched member and one role update for the whole bundle.
                    try:
                        member = await member.edit(roles=[*member.roles[1:], *missing],
                                                   reason=f"Staff application {seed} accepted by {i.user.id}")
                    except discord.HTTPException:
                        return await self.notice(i, "Role assignment was interrupted. Check the applicant's roles and retry Accept to finish.")
                if not member or not all(member.get_role(rid) for rid in self.roles):
                    return await self.notice(i, "I couldn't confirm all three roles. Check the roles and retry Accept.")
            decision = "Accepted" if accepted else "Declined"
            await msg.edit(**self.payload(review(owner, seed, answers, decision, i.user.id), True))
            text = ("Welcome to the Florida State Roleplay staff team! Your three staff roles have been assigned."
                    if accepted else "Thank you for applying to Florida State Roleplay. The team has decided not to move forward with your application.")
            try:
                recipient = member if accepted else await self.bot.fetch_user(owner)
                await recipient.send(**self.note(f"Staff Application · {decision}", text), nonce=f"appdm{seed}")
            except discord.HTTPException:
                return await self.notice(i, f"{decision}. Discord couldn't deliver the applicant's DM.")
            await self.notice(i, f"{decision}. The applicant has been notified.")

