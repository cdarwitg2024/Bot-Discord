import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from Games import Games
from ofertas.Ofertas import Ofertas


class Channel:
    id = 42
    guild = SimpleNamespace(me=None)
    read = True

    def __init__(self):
        self.messages = []

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=True, read_message_history=self.read)

    async def history(self, *, limit, after=None, oldest_first=False):
        assert limit is None
        if after is None:
            for msg in reversed(self.messages):
                yield msg

    async def send(self, *, embed, allowed_mentions):
        msg = discord_message("", [embed])
        self.messages.append(msg)
        return msg


def discord_message(text, embeds=()):
    return SimpleNamespace(content=text, embeds=embeds)


class OffersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(Games, "DATABASE", Path(tmp.name) / "test.db"))
        self.enterContext(patch.object(Games, "backend", return_value="sqlite"))
        self.channel = Channel()
        self.cog = Ofertas(None)
        self.cog._fetch_epic_free_games = AsyncMock(return_value=([dict(
            title="Café Luna (Epic Games) Giveaway", description="test",
            banner_image=None, thumbnail_image=None, original_price="10",
            store_url="https://store.epicgames.com/es/p/cafe-luna"
        )], True))
        self.cog._fetch_steam_games = AsyncMock(return_value=([dict(
            raw_data={"title": "Half-Life (Steam) Giveaway"}, appid=70,
            is_free=True, discount_percent=100
        )], True))

    async def test_deleted_and_already_recorded(self):
        with Games.transaction() as db:
            db.execute("CREATE TABLE ofertas_envios (servidor, oferta, reserva)")
            db.execute("INSERT INTO ofertas_envios VALUES (1, 'steam:steam_1', 0)")
        await asyncio.gather(self.cog.scan([self.channel]), self.cog.scan([self.channel]))
        self.assertEqual(len(self.channel.messages), 2)
        self.channel.messages.pop()
        await self.cog.scan([self.channel])
        await self.cog.scan([self.channel])
        self.assertEqual([m.embeds[0].title for m in self.channel.messages], ["Half-Life", "Café Luna"])

    async def test_user_message_and_product_link(self):
        self.channel.messages = [
            discord_message("Miren, CAFE LUNA está gratis"),
            discord_message("https://store.steampowered.com/app/70/anything"),
        ] + [discord_message("otro") for _ in range(150)]
        await self.cog.scan([self.channel])
        self.assertEqual(len(self.channel.messages), 152)

    async def test_missing_permissions(self):
        self.channel.read = False
        await self.cog.scan([self.channel])
        self.assertFalse(self.channel.messages)


class SteamSourcesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", STEAM_MIN_DISCOUNT="85"))
        self.cog = Ofertas(None)
        self.item = dict(type=0, id=70, name="Half-Life", discount_percent=90)
        self.cog._steam_specials = AsyncMock(return_value=[self.item])
        self.price = dict(discount_percent=90, final=100, sale_label="CLP$ 1.000")
        self.cog.get_steam_price = AsyncMock(return_value=self.price)
        self.cog._gamerpower_offers = AsyncMock(return_value=([dict(appid="70", discount_percent=90)], True))

    async def test_duplicate_app_and_fallback(self):
        games, ok = await self.cog._fetch_steam_games()
        self.assertTrue(ok)
        self.assertEqual([game["source"] for game in games], ["Steam"])
        self.cog._steam_specials.side_effect = TimeoutError()
        with self.assertLogs("discord.miku.ofertas", level="WARNING"):
            games, ok = await self.cog._fetch_steam_games()
        self.assertTrue(ok)
        self.assertEqual(games[0]["appid"], "70")

    async def test_discount_and_expiry(self):
        self.cog._gamerpower_offers.return_value = ([], False)
        self.price["discount_percent"] = 80
        self.assertEqual(await self.cog._fetch_steam_games(), ([], True))
        with patch.dict("os.environ", STEAM_MIN_DISCOUNT="75"):
            count, embeds = await self.cog.prepare("Steam")
            self.assertEqual(count, 1)
            self.assertIn("CLP$ 1.000", embeds[0][1].description)
            self.item["discount_expiration"] = 1
            self.assertEqual(await self.cog._fetch_steam_games(), ([], True))
