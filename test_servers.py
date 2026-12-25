"""Offline checks for the server-specific Discord configuration and moderation."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock as A, MagicMock as M

import discord
import bot as app
import server_setup as setup
import network_bans


def guild(number):
    g = M(id=number, text_channels=[], member_count=number, owner_id=number + 1000, unavailable=False)
    g.name = f"Guild {number}"
    g.me.id = 99
    g.get_channel.return_value = g.get_role.return_value = None
    g.get_member.return_value = None
    return g


class TestServers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.g = guild(123)
        setup.bind(self.g)
        await setup.load(self.g)

    async def asyncTearDown(self):
        setup.forget(self.g.id)
        setup.forget(456)
        setup.bind(None)

    async def test_sections(self):
        g = self.g
        data = setup.menu(g).to_components()[0]["components"]
        for opt in next(x for x in data if x["type"] == 1)["components"][0]["options"]:
            form = setup.Editor(g, 1, opt["value"])
            fields = form.to_dict()["components"]
            self.assertTrue(1 <= len(fields) <= 5)
            self.assertTrue(all(f["type"] == 18 for f in fields))
        for v in [app.dashboard_view(), app.assistance_view(None), app.verify_panel()]:
            self.assertNotIn("Florida", str(v.to_components()))
        self.assertNotIn("group", [o[0] for o in setup.cfg().options])
        self.assertEqual(len(setup.cfg().forms), 4)
        editor = setup.Editor(g, 1, "report")
        editor.inputs["questions"]._value = "*Optional"
        with self.assertRaises(ValueError):
            await editor.changes(g)

    async def test_persistence_and_isolation(self):
        g, other = self.g, guild(456)
        await setup.load(other)
        room = M()
        room.permissions_for.return_value.view_channel = False
        posts = []
        async def send(content="", *, file):
            msg = NS(author=g.me, id=len(posts)+1, content=content, webhook_id=None,
                     attachments=[NS(filename=file.filename, read=A(return_value=file.fp.read()))])
            posts.insert(0, msg)
            return msg
        async def history(**kwargs):
            for msg in posts:
                yield msg
        async def create(name, **params):
            self.assertFalse(params["overwrites"][g.default_role].view_channel)
            room.topic = params["topic"]
            g.text_channels.append(room)
            return room
        g.create_text_channel = create
        room.history = history
        room.send = send
        room.fetch_message = A(side_effect=lambda ref: next(p for p in posts if p.id == ref))
        editor = setup.Editor(g, 1, "report")
        for key, val in {"name":"Technical Help", "slug":"tech", "questions":"What broke?\n*Screenshot link?"}.items():
            editor.inputs[key]._value = val
        data, _ = await editor.changes(g)
        data.update(staff=31, category=32, transcript_channel=33, pings=[34])
        await setup.save(g, data, ("assistance", b"GIF89a-image"))
        setup.forget(g.id)
        await setup.load(g)
        self.assertFalse(setup.cfg().locked)
        self.assertEqual(setup.cfg().transcript_channel, 33)
        self.assertEqual(app.art_url(setup.cfg().opening), "attachment://assistance.gif")
        self.assertEqual(len(app.art_files(setup.cfg().opening)), 1)
        self.assertFalse(app.Request(31, 32, M(), "report").answers[1][1].required)
        async def evaluate(server, label, slug, staff):
            setup.bind(server)
            await asyncio.sleep(0)
            self.assertEqual(setup.cfg().staff, staff)
            self.assertEqual(app.ticket_name("report", "pat", 1), slug + "-pat")
            self.assertIn(label, str(app.category_menu(1).to_components()))
        await asyncio.gather(evaluate(g, "Technical Help", "tech", 31), evaluate(other, "Report", "report", 0))
        self.assertTrue(app.ticket_state(NS(topic="fsrp:44:31")))
        setup.bind(other)
        self.assertIsNone(app.ticket_state(NS(topic="fsrp:44:31")))

    async def test_bans(self):
        bot = M()
        bot.command.side_effect = lambda **kwargs: lambda f: setattr(bot, "run", f)
        bot.application_info = A(return_value=NS(team=None, owner=NS(id=11)))
        bot.user.id = 99
        bot.guilds = [guild(k) for k in range(4)]
        network_bans.register(bot)
        for g in bot.guilds:
            g.ban = A()
            g.unban = A()
            g.fetch_ban = A(side_effect=discord.NotFound(M(status=404, reason="Not Found"), {"code":10026,"message":"Unknown Ban"}))
        first, second, third, fourth = bot.guilds
        second.fetch_ban = A(return_value=NS(reason="Local decision"))
        third.me.guild_permissions.ban_members = False
        ctx = M(invoked_with="globalban")
        ctx.author.id = 22
        ctx.send = A()
        uid = 999999999999999999
        await bot.run(ctx, str(uid))
        first.fetch_ban.assert_not_awaited()
        ctx.author.id = 11
        await bot.run(ctx, f"<@{uid}>", reason="Network rule")
        self.assertEqual(first.ban.await_args.kwargs["delete_message_seconds"], 0)
        self.assertEqual(fourth.ban.await_args.args[0].id, uid)
        second.ban.assert_not_awaited()
        third.ban.assert_not_awaited()
        first.fetch_ban = A(return_value=NS(reason=first.ban.await_args.kwargs["reason"]))
        ctx.invoked_with = "unglobalban"
        await bot.run(ctx, str(uid))
        first.unban.assert_awaited_once()
        second.unban.assert_not_awaited()
        fourth.unban.assert_not_awaited()

    async def test_status(self):
        from unittest.mock import patch
        fake = M(guilds=[guild(500), guild(625), guild(13), guild(1)])
        fake.change_presence = A()
        with patch.object(app, "bot", fake):
            await app.member_status()
        activity = fake.change_presence.await_args.kwargs["activity"]
        self.assertEqual(activity.type, discord.ActivityType.watching)
        self.assertEqual(activity.name, "Over 1,139 Members")


if __name__ == "__main__":
    unittest.main()
