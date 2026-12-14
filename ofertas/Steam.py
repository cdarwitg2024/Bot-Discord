import os
import json
import aiohttp
import urllib.parse
import discord
import re
import tempfile
import threading
import time
import logging
from discord.ext import commands, tasks
from datetime import datetime, timezone
import asyncio

logger = logging.getLogger(__name__)

STATE_VERSION = 2

class Steam(commands.Cog):
    """Módulo para detectar y mostrar juegos gratis en Steam"""

    def __init__(self, bot, start_scheduler=True, database_path=None):
        self.bot = bot
        self.database_path = database_path or "data/steam_giveaways.json"
        self.juegos_actuales = []
        self._scan_lock = asyncio.Lock()
        self._state_lock = threading.RLock()
        self._price_cache = {}
        self._appid_cache = {}
        self._state = self._load_state()
        if not self._save_state():
            logger.error("[Steam] No se pudo guardar el estado inicial.")

        if start_scheduler:
            self.giveaway_detector.start()

    @property
    def notificados(self):
        """IDs ya anunciados o suprimidos por la migración (solo informativo)."""
        with self._state_lock:
            ids = set(self._state.get("legacy_ids", []))
            for offers in self._state.get("delivered", {}).values():
                ids.update(offers)
            return sorted(ids)

    def _normalize_offer_id(self, value):
        text = str(value).strip()
        if not text:
            return ""
        if text.startswith("steam_"):
            return text
        if text.isdigit():
            return f"steam_{text}"
        return text

    def _new_state(self, baseline_done=True):
        return {
            "version": STATE_VERSION,
            "legacy_ids": [],
            "delivered": {},
            "baseline_done": baseline_done,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _load_state(self):
        """
        Política de migración del formato anterior:
        la lista global antigua no sabe qué servidor recibió cada oferta. Se
        convierte en ``legacy_ids`` y el primer escaneo exitoso toma todas las
        ofertas activas como línea base; no se anuncian. Solo las ofertas que
        aparezcan después se entregan por servidor.
        """
        if not os.path.exists(self.database_path):
            return self._new_state(baseline_done=True)

        try:
            with open(self.database_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            logger.exception("[Steam] No se pudo leer el estado; se migrará sin anuncios viejos.")
            return self._new_state(baseline_done=False)

        if isinstance(data, list):
            legacy = {self._normalize_offer_id(item) for item in data if self._normalize_offer_id(item)}
            state = self._new_state(baseline_done=False)
            state["legacy_ids"] = sorted(legacy)
            logger.info(
                "[Steam] Migrando estado global antiguo: %d IDs; se aplicará línea base en el próximo escaneo.",
                len(legacy),
            )
            return state

        if isinstance(data, dict):
            delivered = {}
            raw_delivered = data.get("delivered", {})
            if isinstance(raw_delivered, dict):
                for guild_id, offers in raw_delivered.items():
                    if isinstance(offers, dict):
                        delivered[str(guild_id)] = {
                            self._normalize_offer_id(offer_id): str(timestamp)
                            for offer_id, timestamp in offers.items()
                            if self._normalize_offer_id(offer_id)
                        }
                    elif isinstance(offers, list):
                        delivered[str(guild_id)] = {
                            self._normalize_offer_id(offer_id): ""
                            for offer_id in offers
                            if self._normalize_offer_id(offer_id)
                        }

            raw_legacy = data.get("legacy_ids", data.get("notificados", []))
            legacy = {
                self._normalize_offer_id(item)
                for item in raw_legacy
                if self._normalize_offer_id(item)
            }
            baseline_done = data.get("baseline_done")
            if baseline_done is None:
                baseline_done = bool(delivered)

            state = self._new_state(baseline_done=bool(baseline_done))
            state["legacy_ids"] = sorted(legacy)
            state["delivered"] = delivered
            return state

        logger.error("[Steam] Formato de estado desconocido; se usará línea base para evitar anuncios viejos.")
        return self._new_state(baseline_done=False)

    def _save_state(self):
        """Escribe el estado completo mediante archivo temporal y os.replace()."""
        with self._state_lock:
            self._state["version"] = STATE_VERSION
            self._state["updated_at"] = datetime.now(timezone.utc).isoformat()
            directory = os.path.dirname(self.database_path) or "."
            temp_path = None
            try:
                os.makedirs(directory, exist_ok=True)
                fd, temp_path = tempfile.mkstemp(
                    prefix=f"{os.path.basename(self.database_path)}.",
                    suffix=".tmp",
                    dir=directory,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self._state, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, self.database_path)
                return True
            except Exception:
                logger.exception("[Steam] Error guardando el estado.")
                if temp_path:
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
                return False

    def _apply_baseline(self, games):
        """Marca las ofertas activas actuales como línea base y no las anuncia."""
        current_ids = {
            self._normalize_offer_id(game.get("id"))
            for game in games
            if self._normalize_offer_id(game.get("id"))
        }
        with self._state_lock:
            self._state["legacy_ids"] = sorted(set(self._state.get("legacy_ids", [])) | current_ids)
            self._state["baseline_done"] = True
        self._save_state()
        logger.info(
            "[Steam] Migración: %d ofertas activas tomadas como línea base; no se anunciarán.",
            len(current_ids),
        )

    def _mark_delivered(self, guild_id, offer_id):
        with self._state_lock:
            guild_key = str(guild_id)
            self._state["delivered"].setdefault(guild_key, {})[offer_id] = datetime.now(timezone.utc).isoformat()
        if not self._save_state():
            logger.error("[Steam] Envío realizado pero no se pudo persistir el estado.")

    def _guild_has_delivery(self, guild_id, offer_id):
        with self._state_lock:
            return offer_id in self._state.get("delivered", {}).get(str(guild_id), {})

    def _is_legacy(self, offer_id):
        with self._state_lock:
            return offer_id in set(self._state.get("legacy_ids", []))

    def _find_channel(self, guild):
        for name in ("juegos-steam", "juegos steam"):
            channel = discord.utils.get(guild.text_channels, name=name)
            if channel:
                return channel
        return None

    def cog_unload(self):
        self.giveaway_detector.cancel()

    @commands.Cog.listener()
    async def on_ready(self):
        print("✅ El Cog 'Steam' se ha cargado correctamente.")
        print(f"   🎮 Monitorizando juegos 100% GRATIS y ofertas destacadas en Steam")
        print(f"   📢 Canal de notificaciones: juegos-steam")
        print(f"   ⏰ Escaneo automático cada 1 hora")
        print(f"   📊 {len(self.notificados)} juegos ya notificados previamente")
        print(f"   💡 Usa !steamfree para ver los juegos gratis actuales")
        
        await self.bot.wait_until_ready()
        await asyncio.sleep(5)
        print("[Steam] 🔍 Escaneo inicial al iniciar el bot...")
        await self._check_and_notify_games()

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
        if info.get("is_free"):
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

        if discount >= 85:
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
            "reason": f"descuento {discount}% por debajo del umbral de 85%",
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
        title_clean = title_clean.replace("Giveaway", "").replace("Free", "").strip()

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

        if not date_text:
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

    async def _fetch_steam_games(self):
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

            worth = game.get("worth", "N/A")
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
            logger.info("[Steam] ℹ️ Consulta exitosa, pero ninguna oferta superó la verificación.")
        else:
            logger.info("[Steam] ✅ %d oferta(s) verificadas y anunciables.", len(offers))
        return offers, True

    async def get_steam_games(self):
        """Compatibilidad: devuelve solo la lista de ofertas verificadas."""
        games, _ = await self._fetch_steam_games()
        return games

    async def _check_and_notify_games(self):
        """
        Escanea y entrega por servidor. El estado se registra solo después de un
        channel.send exitoso; un canal ausente o un fallo queda pendiente.
        El lock impide duplicados si dos escaneos se solapan.
        """
        async with self._scan_lock:
            giveaways, query_ok = await self._fetch_steam_games()
            if not query_ok:
                return

            self.juegos_actuales = giveaways

            if not self._state.get("baseline_done"):
                self._apply_baseline(giveaways)
                return

            if not giveaways:
                logger.info("[Steam] ℹ️ No hay ofertas verificadas disponibles en este momento.")
                return

            enviados = 0
            for game in giveaways:
                offer_id = self._normalize_offer_id(game.get("id"))
                if not offer_id:
                    logger.warning("[Steam] ⚠️ Oferta sin ID; se omite: %s", game.get("title"))
                    continue
                if self._is_legacy(offer_id):
                    continue

                discount = game.get("discount_percent")
                is_free = bool(game.get("is_free")) and discount == 100
                if not is_free and (discount is None or discount < 85):
                    logger.warning(
                        "[Steam] ⏭️ Omitida '%s': no cumple el umbral de 85%% ni es gratis confirmado.",
                        game.get("title"),
                    )
                    continue

                embed, _ = await self.clean_giveaway_embed(
                    game.get("raw_data", {}),
                    discount,
                    True,
                    is_free,
                    appid=game.get("appid"),
                )
                if not embed:
                    logger.error("[Steam] ❌ No se pudo construir el anuncio de %s; queda pendiente.", offer_id)
                    continue

                if is_free:
                    content = "📢 **¡NUEVO JUEGO 100% GRATIS EN STEAM!** @everyone"
                else:
                    content = f"🔥 **¡NUEVA OFERTA DESTACADA EN STEAM!** {discount:.0f}% de descuento @everyone"

                for guild in list(self.bot.guilds):
                    if self._guild_has_delivery(guild.id, offer_id):
                        continue

                    channel = self._find_channel(guild)
                    if not channel:
                        logger.warning(
                            "[Steam] ⚠️ No hay canal en %s; la oferta %s queda pendiente.",
                            guild.name,
                            offer_id,
                        )
                        continue

                    try:
                        await channel.send(content=content, embed=embed)
                    except Exception:
                        logger.exception(
                            "[Steam] ❌ Falló el envío de %s en %s; queda pendiente.",
                            offer_id,
                            guild.name,
                        )
                        continue

                    self._mark_delivered(guild.id, offer_id)
                    enviados += 1
                    logger.info(
                        "[Steam] ✅ Notificación enviada en %s -> %s",
                        guild.name,
                        channel.name,
                    )

            if enviados:
                logger.info("[Steam] ✅ %d envío(s) realizados en este escaneo.", enviados)
            else:
                logger.info("[Steam] ℹ️ Sin envíos nuevos; las ofertas pendientes se reintentarán.")

    @tasks.loop(hours=1)
    async def giveaway_detector(self):
        await self.bot.wait_until_ready()
        print("[Steam] 🔍 Escaneo automático cada hora...")
        await self._check_and_notify_games()

    def save_database(self):
        """Compatibilidad: guarda el estado per-servidor de forma atómica."""
        return self._save_state()

    @commands.command(name="steamfree", aliases=["steamgratis"], help="Muestra las ofertas destacadas en Steam (85% a 100% descuento).")
    async def steam_free_games(self, ctx):
        """
        Comando manual para listar ofertas destacadas.
        Es solo consulta: no marca ofertas como anunciadas.
        """
        async with ctx.typing():
            await ctx.send("🔍 Buscando ofertas destacadas en Steam...")

            giveaways, query_ok = await self._fetch_steam_games()

            if not query_ok:
                await ctx.send("❌ No pude consultar GamerPower en este momento.")
                return

            if not giveaways:
                await ctx.send("🔍 Actualmente no hay ofertas destacadas verificadas en Steam.")
                return

            gratis = sum(
                1
                for game in giveaways
                if game.get("is_free") and game.get("discount_percent") == 100
            )

            await ctx.send(
                f"🎁 **¡{len(giveaways)} ofertas destacadas disponibles en Steam!** "
                f"({gratis} juegos 100% GRATIS)"
            )

            for game in giveaways:
                discount = game.get("discount_percent")
                is_free = bool(game.get("is_free")) and discount == 100
                embed, _ = await self.clean_giveaway_embed(
                    game.get("raw_data", {}),
                    discount,
                    True,
                    is_free,
                    appid=game.get("appid"),
                )
                if embed:
                    await ctx.send(embed=embed)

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

            await ctx.send(content=f"🎮 **Resultado para:** `{juego_nombre}`\n{store_url}", embed=embed)

    @commands.command(name="steamdebug", help="[DEBUG] Muestra todas las ofertas de Steam desde GamerPower")
    async def steam_debug(self, ctx):
        async with ctx.typing():
            await ctx.send("🔍 Buscando ofertas en GamerPower para Steam...")
            
            url = "https://www.gamerpower.com/api/giveaways"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=15) as response:
                    if response.status == 200:
                        data = await response.json()
                        
                        if isinstance(data, list) and data:
                            mensaje = "**📊 Ofertas de Steam según GamerPower:**\n\n"
                            contador = 0
                            
                            for game in data:
                                platform = game.get("platforms", "").lower()
                                if "steam" not in platform:
                                    continue
                                
                                status = game.get("status", "Unknown")
                                if status.lower() != "active":
                                    continue
                                    
                                title = game.get("title", "Sin título")
                                worth = game.get("worth", "N/A")
                                end_date = game.get("end_date", "N/A")
                                
                                contador += 1
                                mensaje += f"**{contador}.** {title}\n"
                                mensaje += f"   • Precio: {worth}\n"
                                mensaje += f"   • Fin: {end_date}\n\n"
                                
                                if len(mensaje) > 1800:
                                    await ctx.send(mensaje)
                                    mensaje = ""
                            
                            if mensaje:
                                await ctx.send(mensaje)
                            
                            await ctx.send(f"✅ Total de ofertas encontradas: {contador}")
                        else:
                            await ctx.send("❌ No se encontraron ofertas en GamerPower")
                    else:
                        await ctx.send(f"❌ Error en GamerPower: {response.status}")


async def setup(bot):
    await bot.add_cog(Steam(bot))