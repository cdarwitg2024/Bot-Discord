"""Ofertas de Steam y Epic en un canal por servidor."""
import asyncio
import logging
import os
import re
import time
import urllib.parse
import unicodedata
from datetime import datetime, timezone

import aiohttp
import discord
from discord.ext import commands, tasks

from Games.Games import transaction

logger = logging.getLogger("discord.miku.ofertas")


def steam_min_discount():
    try:
        value = int(os.getenv("STEAM_MIN_DISCOUNT", "85"))
    except ValueError:
        return 85
    return value if 1 <= value <= 100 else 85


def configured_channel():
    return os.getenv("OFERTAS_CANAL", "Ofertas-Juegos").strip()


def channel_for(guild):
    value = configured_channel().lstrip("#")
    if not value or guild is None:
        return None
    if value.isdecimal():
        return discord.utils.get(guild.text_channels, id=int(value))
    matches = [c for c in guild.text_channels if c.name.casefold() == value.casefold()]
    return matches[0] if len(matches) == 1 else None


def normalize(text):
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", text))


def product_links(text):
    # No equiparar enlaces genéricos al catálogo de juegos gratis.
    return set(re.findall(
        r"(?:store\.steampowered\.com/app/|steam://store/)(\d+)\b"
        r"|store\.epicgames\.com/(?:[\w-]+/)?p/([\w-]+)"
        r"|gamerpower\.com/open/([\w-]+)", text.casefold()
    ))


def mentioned(message, pending):
    parts = [message.content or ""]
    for embed in message.embeds:
        parts.extend([embed.title or "", embed.description or "", embed.url or ""])
        for field in embed.fields:
            parts.extend([field.name, field.value])
    links = product_links("\n".join(parts))
    texts = [normalize(re.sub(r"https?://\S+", "", part)) for part in parts]
    for name, (_, _, urls) in list(pending.items()):
        if links & urls or any(
            f" {name} " in f" {text} "
            for text in texts
        ):
            del pending[name]


def reserve(channel_id, token, release=False):
    # Solo coordina procesos concurrentes. El historial decide qué publicar.
    with transaction() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS ofertas_revision (
                canal BIGINT PRIMARY KEY, token BIGINT NOT NULL
            )
        """)
        if release:
            db.execute("DELETE FROM ofertas_revision WHERE canal=? AND token=?", (channel_id, token))
            return
        return db.execute("""
            INSERT INTO ofertas_revision VALUES (?, ?)
            ON CONFLICT (canal) DO UPDATE SET token=excluded.token
            WHERE ofertas_revision.token < ?
        """, (channel_id, token, token - 600_000_000_000)).rowcount == 1


class Ofertas(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._price_cache = {}
        self._appid_cache = {}

    @commands.Cog.listener()
    async def on_ready(self):
        if configured_channel() and not self.detector.is_running():
            self.detector.start()  # Primera vuelta inmediata, luego cada hora.

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        if self.bot.is_ready() and channel_for(channel.guild) == channel:
            await self.scan([channel])

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        if before.name != after.name:
            await self.on_guild_channel_create(after)

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        channel = channel_for(guild)
        if self.bot.is_ready() and channel:
            await self.scan([channel])

    def cog_unload(self):
        self.detector.cancel()

    async def cog_check(self, ctx):
        channel = channel_for(ctx.guild)
        if not channel or ctx.channel.id != channel.id:
            await ctx.send("Usa el canal de ofertas." if channel else "El canal de ofertas aún no está configurado.")
            return False
        return True

    @tasks.loop(hours=1)
    async def detector(self):
        await self.bot.wait_until_ready()
        channels = [c for g in self.bot.guilds if (c := channel_for(g))]
        if channels:
            await self.scan(channels)
        else:
            logger.warning("No encontré un canal de ofertas único. Comprueba OFERTAS_CANAL.")

    async def scan(self, channels, stores=("Steam", "Epic")):
        logger.info("Revisando %s en %d canal(es)", ", ".join(stores), len(channels))
        results = await asyncio.gather(*(self.prepare(store) for store in stores))
        pending = {}
        summaries = []
        for store, (count, offers) in zip(stores, results):
            summaries.append(f"{store}: {count} ofertas activas." if count is not None
                             else f"{store}: consulta fallida.")
            for name, embed, links in offers:
                pending.setdefault(name, (store, embed, links))
        if pending:
            for channel in channels:
                try:
                    summaries.append(await self.publish(channel, pending.copy()))
                except Exception:
                    logger.exception("No se pudo revisar el canal %s", channel.id)
                    summaries.append("Error al revisar el canal. Comprueba el historial y los permisos.")
        logger.info(" ".join(summaries))
        return summaries

    async def prepare(self, store):
        try:
            fetch = self._fetch_steam_games if store == "Steam" else self._fetch_epic_free_games
            games, ok = await fetch()
            if not ok:
                return None, []
        except Exception:
            logger.exception("Consulta fallida de %s", store)
            return None, []
        offers = []
        for game in games:
            try:
                if store == "Steam":
                    embed, url = await self.clean_giveaway_embed(
                        game["raw_data"], game["discount_percent"], True, game["is_free"], game["appid"]
                    )
                else:
                    embed = await self.create_epic_embed(game)
                    url = game.get("store_url")
                if embed and (name := normalize(embed.title or "")):
                    offers.append((name, embed, product_links(url or "")))
            except Exception:
                logger.exception("Oferta inválida de %s", store)
        return len(games), offers

    async def publish(self, channel, pending):
        perms = channel.permissions_for(channel.guild.me)
        if not (perms.view_channel and perms.read_message_history):
            logger.warning("Falta permiso para leer el historial de %s", channel.id)
            return "Necesito Ver canal y Leer el historial de mensajes para evitar duplicados."
        token = time.time_ns()
        if not await asyncio.to_thread(reserve, channel.id, token):
            return "Ya hay una revisión en curso."
        try:
            # Una pasada compartida por las dos tiendas. No guardar mensajes de usuarios.
            newest = discord.Object(id=discord.utils.time_snowflake(datetime.now(timezone.utc)))
            first = True
            async for msg in channel.history(limit=None):
                if first:
                    newest = msg
                    first = False
                mentioned(msg, pending)
                if not pending:
                    return "Todos los juegos ya se mencionaron en este canal."
            sent = 0
            errors = 0
            for name in list(pending):
                # También cubrir mensajes recibidos durante una revisión larga.
                async for msg in channel.history(limit=None, after=newest, oldest_first=True):
                    newest = msg
                    mentioned(msg, pending)
                if name not in pending:
                    continue
                store, embed, _ = pending.pop(name)
                try:
                    newest = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                    sent += 1
                except discord.HTTPException:
                    logger.exception("Error al anunciar %s en %s", store, channel.id)
                    errors += 1
            return f"Avisos nuevos: {sent}. Errores: {errors}."
        finally:
            await asyncio.to_thread(reserve, channel.id, token, True)

    async def check_now(self, ctx, *stores):
        async with ctx.typing():
            results = await self.scan([ctx.channel], stores)
            await ctx.send("\n".join(results))

    @commands.command(name="ofertas")
    @commands.cooldown(1, 60, commands.BucketType.guild)
    async def ofertas(self, ctx):
        """Revisa ambas tiendas y anuncia solo promociones nuevas."""
        await self.check_now(ctx, "Steam", "Epic")

    @staticmethod
    def _normalize_title_for_match(text):
        return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()

    def _titles_match(self, query, candidate):
        q = self._normalize_title_for_match(query)
        c = self._normalize_title_for_match(candidate)
        if not q or not c:
            return False
        return q == c or q in c or c in q

    async def resolve_steam_appid(self, title):
        """Resuelve AppID y nombre; exige que el resultado se parezca al título."""
        clean_title = re.sub(
            r"\((PC|Steam|Epic Games|Epic|GOG|macOS|Linux|Giveaway|Beta|DLC|Pack)\)",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()
        clean_title = clean_title.replace("Free", "").replace("Giveaway", "").strip()
        cache_key = self._normalize_title_for_match(clean_title)
        now = time.monotonic()
        cached = self._appid_cache.get(cache_key)
        if cached and now - cached[0] < 21600:
            return cached[1]

        query_encoded = urllib.parse.quote(clean_title)
        url = f"https://store.steampowered.com/api/storesearch/?term={query_encoded}&l=spanish"
        result = (None, None)
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    response.raise_for_status()
                    data = await response.json()
            for item in data.get("items", [])[:5]:
                name = item.get("name", "")
                if self._titles_match(clean_title, name):
                    result = (item.get("id"), name)
                    break
            self._appid_cache[cache_key] = (now, result)
        except Exception as exc:
            logger.warning("[Steam AppID] Error buscando '%s': %s", clean_title, exc)
        return result

    async def get_steam_appid(self, title):
        """Compatibilidad: devuelve solo el AppID."""
        appid, _ = await self.resolve_steam_appid(title)
        return appid

    async def get_steam_price(self, appid):
        """
        Verifica el precio real en la tienda de Steam para el país configurado.
        No usa 'worth' de GamerPower como prueba de descuento.
        """
        if appid is None:
            return None

        key = str(appid)
        now = time.monotonic()
        cached = self._price_cache.get(key)
        if cached and now - cached[0] < 1800:
            return cached[1]

        cc = os.getenv("STEAM_COUNTRY_CODE", "CL")
        url = (
            "https://store.steampowered.com/api/appdetails"
            f"?appids={urllib.parse.quote(str(appid))}&cc={cc}&l=spanish"
        )
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    response.raise_for_status()
                    data = await response.json()
        except Exception as exc:
            logger.warning("[Steam Precio] No se pudo verificar AppID %s: %s", appid, exc)
            return None

        entry = data.get(str(appid))
        if not isinstance(entry, dict) or not entry.get("success"):
            self._price_cache[key] = (now, None)
            return None

        info = entry.get("data") or {}
        if info.get("type") != "game":
            return None
        if info.get("is_free") and not info.get("price_overview"):
            price_info = {
                "discount_percent": 0,
                "final": 0,
                "initial": 0,
                "currency": None,
                "is_free_to_play": True,
            }
        else:
            overview = info.get("price_overview")
            if not isinstance(overview, dict):
                price_info = None
            else:
                try:
                    discount = int(overview.get("discount_percent"))
                except (TypeError, ValueError):
                    discount = None
                price_info = {
                    "discount_percent": discount,
                    "final": overview.get("final"),
                    "initial": overview.get("initial"),
                    "currency": overview.get("currency"),
                    "original_label": overview.get("initial_formatted"),
                    "sale_label": overview.get("final_formatted"),
                    "is_free_to_play": False,
                }
        self._price_cache[key] = (now, price_info)
        return price_info

    @staticmethod
    def _has_term(text, term):
        if " " in term or "-" in term:
            return term in text
        return re.search(rf"\b{re.escape(term)}\b", text) is not None

    def _classify_title(self, title):
        """Distingue juego completo, DLC, demo, beta y fin de semana gratuito."""
        title_lower = title.casefold()

        free_weekend_terms = (
            "free weekend",
            "free-to-play weekend",
            "free to play weekend",
            "juego gratis de fin de semana",
            "fin de semana gratis",
        )
        for term in free_weekend_terms:
            if term in title_lower:
                return "free_weekend", f"es un fin de semana gratuito ('{term}')"

        demo_terms = (
            "demo",
            "free trial",
            "prueba gratis",
            "playtest",
            "beta",
            "early access trial",
        )
        for term in demo_terms:
            if self._has_term(title_lower, term):
                return "demo", f"es una demo/prueba ('{term}')"

        dlc_keywords = [
            "dlc", "pack", "bundle", "skin", "weapon", "armor", "outfit",
            "costume", "emblem", "decal", "helmet", "armour", "items",
            "addon", "add-on", "expansion", "soundtrack", "ost", "artbook",
            "upgrade", "booster", "coins", "currency", "points", "beginner",
            "starter", "kit",
        ]
        for word in dlc_keywords:
            if self._has_term(title_lower, word):
                return "dlc", f"parece DLC/pack ('{word}')"

        return "game", ""

    def _is_game_complete(self, title):
        """Compatibilidad: True solo si el título es un juego completo."""
        return self._classify_title(title)[0] == "game"

    def _classify_offer(self, game, price_info):
        """
        Decide si una oferta es anunciable. ``worth`` solo se usa para mostrar;
        la prueba de precio viene de Steam (price_overview).
        """
        title = game.get("title", "")
        kind, title_reason = self._classify_title(title)
        if kind != "game":
            return {
                "auto_announce": False,
                "kind": kind,
                "discount_percent": None,
                "is_free": False,
                "reason": title_reason,
            }

        raw_type = str(game.get("type", "")).strip().lower()
        if raw_type and raw_type not in {"game", "games"}:
            return {
                "auto_announce": False,
                "kind": raw_type,
                "discount_percent": None,
                "is_free": False,
                "reason": f"GamerPower lo clasifica como '{raw_type}', no como juego",
            }

        if not price_info:
            return {
                "auto_announce": False,
                "kind": "game",
                "discount_percent": None,
                "is_free": False,
                "reason": "sin precio verificable en la tienda de Steam",
            }

        if price_info.get("is_free_to_play"):
            return {
                "auto_announce": False,
                "kind": "game",
                "discount_percent": None,
                "is_free": False,
                "reason": "es free-to-play permanente, no una entrega gratuita",
            }

        discount = price_info.get("discount_percent")
        final = price_info.get("final")
        if discount is None:
            return {
                "auto_announce": False,
                "kind": "game",
                "discount_percent": None,
                "is_free": False,
                "reason": "porcentaje de descuento no verificable",
            }

        if discount >= 100:
            if final in (0, "0"):
                return {
                    "auto_announce": True,
                    "kind": "game",
                    "discount_percent": 100,
                    "is_free": True,
                    "reason": "100% gratis confirmado por price_overview de Steam",
                    "verification": "steam_price_overview",
                }
            return {
                "auto_announce": False,
                "kind": "game",
                "discount_percent": discount,
                "is_free": False,
                "reason": "dice 100% pero el precio final no es 0",
            }

        if discount >= steam_min_discount():
            return {
                "auto_announce": True,
                "kind": "game",
                "discount_percent": discount,
                "is_free": False,
                "reason": f"descuento verificado de {discount}%",
                "verification": "steam_price_overview",
            }

        return {
            "auto_announce": False,
            "kind": "game",
            "discount_percent": discount,
            "is_free": False,
            "reason": f"descuento {discount}% por debajo del umbral de {steam_min_discount()}%",
        }

    def _parse_date(self, value, label):
        if not value or value == "N/A":
            return None
        try:
            if " " in value:
                parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                return parsed.replace(tzinfo=timezone.utc)
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception as exc:
            logger.warning("[Steam Date] No se pudo interpretar %s '%s': %s", label, value, exc)
            return None

    async def clean_giveaway_embed(self, g, discount_percent=None, is_game=True, is_free=False, appid=None):
        """Construye un Embed para una oferta ya verificada."""
        title = g.get("title", "")
        title_clean = re.sub(
            r"\((PC|Steam|Epic Games|Epic|GOG|macOS|Linux|Giveaway|Beta|DLC|Pack)\)",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()
        title_clean = title_clean.replace("Giveaway", "").strip()

        worth = g.get("worth", "N/A")
        claim_url = g.get("open_giveaway_url")
        image_url = g.get("image") or g.get("thumbnail")

        if appid is None:
            appid, _ = await self.resolve_steam_appid(title_clean)

        if appid:
            browser_url = f"https://store.steampowered.com/app/{appid}"
            image_url = f"https://cdn.akamai.steamstatic.com/steam/apps/{appid}/header.jpg"
        else:
            browser_url = claim_url

        end_date_str = g.get("end_date")
        date_text = ""
        end_date = self._parse_date(end_date_str, "end_date")
        if end_date:
            if end_date > datetime.now(timezone.utc):
                ts = int(end_date.timestamp())
                date_text = f" hasta el **<t:{ts}:d>** a las **<t:{ts}:t>**"
            else:
                date_text = " *(Oferta expirada ⏰)*"
        elif end_date_str and end_date_str != "N/A":
            date_text = f" hasta **{end_date_str}**"

        if not date_text and not g.get("direct_steam"):
            date_text = " *(Hasta agotar existencias ⏰)*"

        worth_clean = None
        if worth and worth != "N/A":
            worth_clean = worth
            if not worth.startswith("$") and worth[0].isdigit():
                worth_clean = f"${worth}"

        if is_free and discount_percent == 100:
            descuento_text = "**100% GRATIS** 🎉"
        elif discount_percent is not None:
            descuento_text = f"**{discount_percent:.0f}% de descuento** 🔥"
        else:
            descuento_text = "**Descuento no verificado** ⚠️"

        tipo = "🎮 **Juego Completo**" if is_game else "📦 **DLC/Pack**"
        price_prefix = f"~~{worth_clean}~~ " if worth_clean else ""

        if not is_free and g.get("sale_label"):
            price_prefix += f"**{g['sale_label']}** · "

        embed = discord.Embed(
            title=title_clean,
            color=0x2b2d31,
            timestamp=datetime.now(timezone.utc),
        )
        embed.description = (
            f"{tipo}\n{price_prefix}{descuento_text}{date_text}\n\n"
            f"👉 **[Abrir en el explorador ↗]({browser_url})**"
        )

        if image_url:
            embed.set_image(url=image_url)

        embed.set_footer(
            text="Steam - Ofertas Destacadas",
            icon_url="https://upload.wikimedia.org/wikipedia/commons/c/c1/Steam_Logo.png",
        )
        return embed, browser_url

    async def _fetch_gamerpower_steam(self):
        """Descarga ofertas activas de Steam; lanza excepción si la consulta falla."""
        url = "https://www.gamerpower.com/api/giveaways"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=15) as response:
                response.raise_for_status()
                data = await response.json()
        if not isinstance(data, list):
            raise ValueError("GamerPower devolvió un formato inesperado")
        return [
            game
            for game in data
            if "steam" in game.get("platforms", "").lower()
            and game.get("status", "").lower() == "active"
        ]

    async def _steam_specials(self):
        params = {"cc": os.getenv("STEAM_COUNTRY_CODE", "CL").lower(), "l": "spanish"}
        url = "https://store.steampowered.com/api/featuredcategories/"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url, params=params) as response:
                response.raise_for_status()
                return (await response.json())["specials"]["items"]

    async def _featured_offers(self):
        offers = []
        for item in await self._steam_specials():
            appid = item.get("id")
            if not appid or item.get("type") != 0 or (item.get("discount_percent") or 0) < steam_min_discount():
                continue
            expiry = item.get("discount_expiration")
            if expiry and expiry <= time.time():
                continue
            price = await self.get_steam_price(appid)
            if not price:
                continue
            raw = {
                "title": item["name"], "type": "game", "direct_steam": True,
                "worth": price.get("original_label"),
                "sale_label": price.get("sale_label"),
                "end_date": datetime.fromtimestamp(expiry, timezone.utc).isoformat() if expiry else None,
            }
            decision = self._classify_offer(raw, price)
            if decision["auto_announce"]:
                offers.append({
                    "appid": appid, "raw_data": raw, "source": "Steam",
                    "discount_percent": decision["discount_percent"], "is_free": decision["is_free"],
                })
        return offers, True

    async def _fetch_steam_games(self):
        results = await asyncio.gather(
            self._featured_offers(), self._gamerpower_offers(), return_exceptions=True
        )
        by_app = {}
        success = False
        for source, result in zip(("Steam", "GamerPower"), results):
            if isinstance(result, Exception):
                logger.warning("Falló la consulta de %s: %s", source, result)
                continue
            games, ok = result
            success |= ok
            for game in games:
                by_app.setdefault(str(game["appid"]), game)
        offers = sorted(by_app.values(), key=lambda game: game["discount_percent"], reverse=True)
        return offers, success

    async def _gamerpower_offers(self):
        """Devuelve (ofertas_anunciables, consulta_exitosa)."""
        try:
            raw_offers = await self._fetch_gamerpower_steam()
        except Exception as exc:
            logger.error("[Steam] ❌ Consulta a GamerPower fallida: %s", exc)
            return [], False

        if not raw_offers:
            logger.info("[Steam] ℹ️ GamerPower respondió correctamente sin ofertas de Steam.")
            return [], True

        now = datetime.now(timezone.utc)
        offers = []
        for game in raw_offers:
            title = game.get("title", "")
            kind, title_reason = self._classify_title(title)
            if kind != "game":
                logger.info("[Steam] ⏭️ Omitida '%s': %s", title, title_reason)
                continue

            raw_type = str(game.get("type", "")).strip().lower()
            if raw_type and raw_type not in {"game", "games"}:
                logger.info("[Steam] ⏭️ Omitida '%s': GamerPower la clasifica como '%s'.", title, raw_type)
                continue

            end_date = self._parse_date(game.get("end_date"), "end_date")
            if end_date and end_date < now:
                logger.info("[Steam] ⏭️ Omitida '%s': oferta expirada.", title)
                continue

            appid, matched_name = await self.resolve_steam_appid(title)
            price_info = await self.get_steam_price(appid) if appid else None
            decision = self._classify_offer(game, price_info)
            if not decision["auto_announce"]:
                logger.info("[Steam] ⏭️ Omitida '%s': %s", title, decision["reason"])
                continue

            worth = price_info.get("original_label") or game.get("worth", "N/A")
            game = dict(game, worth=worth, sale_label=price_info.get("sale_label"))
            offers.append({
                "id": f"steam_{game.get('id')}",
                "title": title,
                "description": game.get("description", "Sin descripción disponible"),
                "original_price": worth,
                "store_url": game.get("open_giveaway_url", ""),
                "banner_image": game.get("image") or game.get("thumbnail"),
                "thumbnail_image": game.get("thumbnail") or game.get("image"),
                "start_date": self._parse_date(game.get("start_date"), "start_date"),
                "end_date": end_date,
                "raw_data": game,
                "source": "GamerPower+Steam",
                "discount_percent": decision["discount_percent"],
                "is_game": True,
                "is_free": decision["is_free"],
                "appid": appid,
                "matched_name": matched_name,
                "verification": decision.get("verification"),
            })

        offers.sort(
            key=lambda item: (
                1 if item.get("is_free") else 0,
                item.get("discount_percent") or 0,
            ),
            reverse=True,
        )
        if not offers:
            logger.info("[GamerPower] Ninguna oferta de Steam superó la verificación.")
        else:
            logger.info("[Steam] ✅ %d oferta(s) verificadas y anunciables.", len(offers))
        return offers, True

    def _normalize_title(self, title):
        """Normaliza el título para comparar juegos"""
        # Eliminar "(Epic Games) Giveaway" y similares
        clean = re.sub(r"\(Epic Games\) Giveaway", "", title, flags=re.IGNORECASE)
        clean = re.sub(r"Giveaway", "", clean, flags=re.IGNORECASE)
        clean = re.sub(r"\(Epic Games\)", "", clean, flags=re.IGNORECASE)
        clean = clean.strip()
        return clean.lower()

    def _parse_gamerpower_date(self, value, label):
        if not value or value == "N/A":
            return None
        try:
            if " " in value:
                parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                return parsed.replace(tzinfo=timezone.utc)
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception as exc:
            logger.warning("[GamerPower] No se pudo interpretar %s '%s': %s", label, value, exc)
            return None

    async def _fetch_epic_free_games(self):
        """
        Consulta ambas fuentes y devuelve (juegos, consulta_exitosa).
        Una fuente caída no descarta los resultados válidos de la otra.
        """
        todos_los_juegos = {}
        gamerpower_ok = False
        epic_ok = False

        logger.info("[Epic Games] 🔍 Buscando en GamerPower...")
        try:
            gamerpower_games = await self.get_gamerpower_games()
            gamerpower_ok = True
            if gamerpower_games:
                logger.info("[Epic Games] ✅ GamerPower: %d promociones válidas.", len(gamerpower_games))
            else:
                logger.info("[Epic Games] ℹ️ GamerPower respondió correctamente sin promociones de Epic.")
            for game in gamerpower_games:
                key = self._normalize_title(game.get("title", ""))
                if key:
                    todos_los_juegos[key] = game
        except Exception as exc:
            logger.error("[Epic Games] ❌ Consulta a GamerPower fallida: %s", exc)

        logger.info("[Epic Games] 🔍 Buscando en API de Epic...")
        try:
            epic_games = await self.get_epic_api_games()
            epic_ok = True
            if epic_games:
                logger.info("[Epic Games] ✅ Epic API: %d promociones válidas.", len(epic_games))
            else:
                logger.info("[Epic Games] ℹ️ Epic API respondió correctamente sin promociones.")
            for game in epic_games:
                key = self._normalize_title(game.get("title", ""))
                if key:
                    todos_los_juegos[key] = game
        except Exception as exc:
            logger.error("[Epic Games] ❌ Consulta a Epic API fallida: %s", exc)

        if not gamerpower_ok and not epic_ok:
            logger.error("[Epic Games] ❌ Ambas consultas fallaron; no hay resultados que mostrar.")
            return [], False

        free_games = list(todos_los_juegos.values())
        if free_games:
            logger.info("[Epic Games] ✅ Total combinado: %d juegos 100%% GRATIS.", len(free_games))
        else:
            logger.info("[Epic Games] ℹ️ Consulta exitosa sin promociones activas en las fuentes que respondieron.")
        return free_games, True

    async def get_gamerpower_games(self):
        """
        Obtiene juegos gratis de Epic desde GamerPower API.
        Lanza excepción si la consulta falla; una lista vacía es una consulta exitosa.
        """
        url = "https://www.gamerpower.com/api/giveaways"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=15) as response:
                response.raise_for_status()
                data = await response.json()

        if not isinstance(data, list):
            raise ValueError("GamerPower devolvió un formato inesperado")

        free_games = []
        for game in data:
            platform = game.get("platforms", "").lower()
            status = game.get("status", "").lower()
            if "epic" not in platform or status != "active" or game.get("type", "").lower() != "game":
                continue
            end = self._parse_gamerpower_date(game.get("end_date"), "end_date")
            if end and end <= datetime.now(timezone.utc):
                continue

            worth = game.get("worth", "N/A")
            if worth == "N/A" or worth == "":
                worth = "Gratis"

            free_games.append({
                "id": f"gp_{game.get('id')}",
                "title": game.get("title", "Juego sin título"),
                "description": game.get("description", "Sin descripción disponible"),
                "original_price": worth,
                "store_url": game.get("open_giveaway_url", ""),
                "banner_image": game.get("image") or game.get("thumbnail"),
                "thumbnail_image": game.get("thumbnail") or game.get("image"),
                "start_date": self._parse_gamerpower_date(game.get("start_date"), "start_date"),
                "end_date": self._parse_gamerpower_date(game.get("end_date"), "end_date"),
                "raw_data": game,
                "source": "GamerPower",
            })
        return free_games

    async def get_epic_api_games(self):
        """
        Consulta la API oficial de Epic por su nombre de dominio. aiohttp valida
        el certificado y el hostname; no se reemplaza el dominio por una IP.
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        }
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        url = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"

        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as response:
                response.raise_for_status()
                data = await response.json()

        games = data.get("data", {}).get("Catalog", {}).get("searchStore", {}).get("elements", [])
        if not isinstance(games, list):
            raise ValueError("Epic API devolvió un formato inesperado")

        todos_los_juegos = {}
        for game in games:
            if not self._is_game_free_100(game) or game.get("offerType") in {"DLC", "ADD_ON"}:
                continue
            game_info = self._process_game_data(game)
            if not game_info or not game_info.get("end_date") or game_info["end_date"] <= datetime.now(timezone.utc):
                continue
            game_info["source"] = "Epic API"
            key = self._normalize_title(game_info.get("title", ""))
            if key:
                todos_los_juegos[key] = game_info
        return list(todos_los_juegos.values())

    def _is_game_free_100(self, game_data):
        """Verifica si un juego está 100% GRATIS"""
        try:
            price = game_data.get("price", {})
            if not price:
                return False

            total_price = price.get("totalPrice", {})

            discount_price = total_price.get("discountPrice")
            final_price = total_price.get("finalPrice")

            fmt_price = total_price.get("fmtPrice", {})
            discount_price_str = fmt_price.get("discountPrice")
            final_price_str = fmt_price.get("finalPrice")

            for price_val in [discount_price, discount_price_str]:
                if price_val is not None:
                    try:
                        if float(price_val) == 0:
                            return True
                    except (ValueError, TypeError):
                        if str(price_val).strip() == "0":
                            return True

            for price_val in [final_price, final_price_str]:
                if price_val is not None:
                    try:
                        if float(price_val) == 0:
                            return True
                    except (ValueError, TypeError):
                        if str(price_val).strip() == "0":
                            return True

            return False

        except Exception as e:
            return False

    def _process_game_data(self, game_data):
        """Procesa los datos del juego de Epic"""
        try:
            title = game_data.get("title", "Juego sin título")
            description = game_data.get("description", "Sin descripción disponible")

            product_slug = game_data.get("productSlug", "")
            if product_slug:
                store_url = f"https://store.epicgames.com/es/p/{product_slug}"
            else:
                store_url = "https://store.epicgames.com/es/free-games"

            price = game_data.get("price", {})
            total_price = price.get("totalPrice", {})
            original_price = total_price.get("fmtPrice", {}).get("originalPrice", "N/A")

            key_images = game_data.get("keyImages", [])
            banner_image = None
            thumbnail_image = None

            for img in key_images:
                img_type = img.get("type", "")
                if img_type == "DieselStoreFrontWide" and not banner_image:
                    banner_image = img.get("url")
                elif img_type == "Thumbnail" and not thumbnail_image:
                    thumbnail_image = img.get("url")
                elif img_type == "OfferImageWide" and not banner_image:
                    banner_image = img.get("url")

            if not banner_image and key_images:
                banner_image = key_images[0].get("url")

            promotions = game_data.get("promotions", {})
            promotional_offers = promotions.get("promotionalOffers", [])

            end_date = None
            start_date = None
            if promotional_offers:
                for offer in promotional_offers:
                    for promo in offer.get("promotionalOffers", []):
                        start = promo.get("startDate")
                        end = promo.get("endDate")
                        if end:
                            try:
                                end_date = datetime.fromisoformat(end.replace('Z', '+00:00'))
                            except:
                                pass
                        if start:
                            try:
                                start_date = datetime.fromisoformat(start.replace('Z', '+00:00'))
                            except:
                                pass
                        if end_date and start_date:
                            break
                    if end_date and start_date:
                        break

            return {
                "id": game_data.get("id"),
                "title": title,
                "description": description,
                "original_price": original_price,
                "store_url": store_url,
                "banner_image": banner_image,
                "thumbnail_image": thumbnail_image,
                "start_date": start_date,
                "end_date": end_date,
                "raw_data": game_data
            }

        except Exception as e:
            print(f"[Epic Games Process] Error: {e}")
            return None

    async def create_epic_embed(self, game_info):
        """Crea un embed para Epic Games"""
        try:
            embed_color = 0x2A2A2A

            # 🔥 Limpiar el título si tiene "(Epic Games) Giveaway"
            title = game_info["title"]
            title = re.sub(r"\(Epic Games\) Giveaway", "", title, flags=re.IGNORECASE)
            title = re.sub(r"Giveaway", "", title, flags=re.IGNORECASE)
            title = re.sub(r"\(Epic Games\)", "", title, flags=re.IGNORECASE)
            title = title.strip()

            embed = discord.Embed(
                title=title,
                description=game_info["description"][:200] + "..." if len(game_info["description"]) > 200 else game_info["description"],
                color=embed_color,
                timestamp=datetime.now(timezone.utc)
            )

            embed.url = game_info["store_url"]

            if game_info["banner_image"]:
                embed.set_image(url=game_info["banner_image"])

            if game_info["thumbnail_image"]:
                embed.set_thumbnail(url=game_info["thumbnail_image"])

            # 🔥 Mostrar precio original correctamente
            original_price = game_info.get("original_price", "N/A")
            if original_price == "N/A" or original_price == "":
                original_price = "Gratis"

            embed.add_field(
                name="💰 Precio",
                value=f"~~{original_price}~~ **¡100% GRATIS!** 🎉",
                inline=False
            )

            # 🔥 Mostrar fechas correctamente
            date_info = ""
            if game_info.get("start_date"):
                start_ts = int(game_info["start_date"].timestamp())
                date_info += f"**Inicio:** <t:{start_ts}:d> a las <t:{start_ts}:t>\n"

            if game_info.get("end_date"):
                end_ts = int(game_info["end_date"].timestamp())
                date_info += f"**Fin:** <t:{end_ts}:d> a las <t:{end_ts}:t>"

            if date_info:
                embed.add_field(
                    name="📅 Período de oferta",
                    value=date_info,
                    inline=False
                )

            embed.add_field(
                name="🔗 Reclamar juego",
                value=f"[Haz clic aquí para reclamarlo]({game_info['store_url']})",
                inline=False
            )

            embed.set_footer(
                text="Epic Games Store - Juego 100% Gratuito",
                icon_url="https://cdn2.unrealengine.com/egs-logo-600x600-d83916b1f170.png"
            )

            return embed

        except Exception as e:
            print(f"[Epic Games Embed] Error: {e}")
            return None

    @commands.command(name="steamfree", aliases=["steamgratis"])
    async def steam_free_games(self, ctx):
        """Busca nuevos descuentos verificados en Steam según el mínimo configurado."""
        await self.check_now(ctx, "Steam")

    @commands.command(name="epicfree", aliases=["epicgratis"])
    async def epic_free_games(self, ctx):
        """Busca nuevos juegos gratis de Epic."""
        await self.check_now(ctx, "Epic")

    @commands.command(name="juegos", aliases=["juego", "precio"], help="Busca el precio y estado de un juego en Steam. Uso: !juegos [nombre del juego]")
    async def query_game_price(self, ctx, *, juego_nombre: str = None):
        if not juego_nombre:
            await ctx.send("ℹ️ Por favor, escribe el nombre del juego. Ejemplo: `!juegos Stardew Valley`.")
            return

        cc = os.getenv("STEAM_COUNTRY_CODE", "CL")
        currency = os.getenv("STEAM_CURRENCY", "CLP")

        async with ctx.typing():
            query_encoded = urllib.parse.quote(juego_nombre)
            url = f"https://store.steampowered.com/api/storesearch/?term={query_encoded}&l=spanish&cc={cc}"

            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(url) as response:
                        if response.status == 200:
                            data = await response.json()
                            items = data.get("items", [])
                        else:
                            await ctx.send(f"❌ Error al conectar con Steam.")
                            return
            except Exception as e:
                print(f"Error en !juegos: {e}")
                await ctx.send("❌ Error de conexión.")
                return

            if not items:
                await ctx.send(f"🔍 No encontré **'{juego_nombre}'** en Steam.")
                return

            game = items[0]
            game_id = game.get("id")
            game_name = game.get("name")
            tiny_image = game.get("tiny_image")
            metascore = game.get("metascore")

            header_image = f"https://cdn.akamai.steamstatic.com/steam/apps/{game_id}/header.jpg"
            store_url = f"https://store.steampowered.com/app/{game_id}"

            platforms = game.get("platforms", {})
            plat_emojis = []
            if platforms.get("windows"): plat_emojis.append("🪟 Windows")
            if platforms.get("mac"): plat_emojis.append("🍎 macOS")
            if platforms.get("linux"): plat_emojis.append("🐧 Linux")
            platforms_str = ", ".join(plat_emojis) if plat_emojis else "Desconocido"

            def format_price(value, curr):
                val = value / 100
                if curr in ["CLP", "COP", "ARS", "UYU"]:
                    return f"${int(val):,}".replace(",", ".") + f" {curr}"
                else:
                    return f"${val:.2f} {curr}"

            price_data = game.get("price")
            if price_data:
                initial = price_data.get("initial")
                final = price_data.get("final")

                if initial == final:
                    price_text = f"**Precio:** {format_price(final, currency)}"
                    embed_color = 0x1b2838
                else:
                    discount_pct = round((1 - final / initial) * 100)
                    price_text = (
                        f"**Precio Original:** ~~{format_price(initial, currency)}~~\n"
                        f"🔥 **Precio en Oferta:** {format_price(final, currency)} (-{discount_pct}%)"
                    )
                    embed_color = 0x2ecc71
            else:
                price_text = "**Precio:** Gratuito / Free-to-Play 🎮"
                embed_color = 0x3498db

            embed = discord.Embed(
                title=game_name,
                url=store_url,
                description=price_text,
                color=embed_color,
                timestamp=datetime.now(timezone.utc)
            )

            embed.set_image(url=header_image)
            if tiny_image:
                embed.set_thumbnail(url=tiny_image)

            embed.add_field(name="🖥️ Plataformas", value=platforms_str, inline=True)

            if metascore:
                embed.add_field(name="🏆 Metascore", value=f"⭐ {metascore}/100", inline=True)
            else:
                embed.add_field(name="🏆 Metascore", value="N/A", inline=True)

            embed.add_field(name="🆔 AppID", value=str(game_id), inline=True)

            embed.set_footer(
                text="Buscador de Tienda Steam",
                icon_url="https://upload.wikimedia.org/wikipedia/commons/c/c1/Steam_Logo.png"
            )

            await ctx.send(allowed_mentions=discord.AllowedMentions.none(), content=f"🎮 **Resultado para:** `{juego_nombre}`\n{store_url}", embed=embed)

async def setup(bot):
    await bot.add_cog(Ofertas(bot))
