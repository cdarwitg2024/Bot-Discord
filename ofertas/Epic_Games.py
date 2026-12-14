import os
import json
import aiohttp
import discord
import tempfile
import threading
from discord.ext import commands, tasks
from datetime import datetime, timezone, timedelta
import logging
import asyncio
import re

# Configurar logging para este módulo
logger = logging.getLogger(__name__)

STATE_VERSION = 2


class EpicGames(commands.Cog):
    """
    Módulo para rastrear juegos gratuitos en Epic Games Store
    """

    def __init__(self, bot, start_scheduler=True, database_path=None):
        self.bot = bot
        self.database_path = database_path or "data/epic_giveaways.json"
        self.juegos_actuales = []

        self.notification_channel = os.getenv("EPIC_CHANNEL", "juegos-epic")
        self.scan_interval_hours = 1
        self._scan_lock = asyncio.Lock()
        self._state_lock = threading.RLock()
        self._state = self._load_state()
        if not self._save_state():
            logger.error("[Epic Games] No se pudo guardar el estado inicial.")

        if start_scheduler:
            self.epic_detector.start()

    @property
    def notificados(self):
        """IDs ya anunciados o suprimidos por la migración (solo informativo)."""
        with self._state_lock:
            ids = set(self._state.get("legacy_ids", []))
            for offers in self._state.get("delivered", {}).values():
                ids.update(offers)
            return sorted(ids)

    def _normalize_offer_id(self, value):
        return str(value).strip()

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
        el JSON antiguo era una lista global de IDs sin servidor. Se conserva como
        ``legacy_ids`` y el primer escaneo exitoso toma todas las ofertas activas
        como línea base. Esas ofertas no se anuncian; solo las que aparezcan
        después del primer escaneo se entregan por servidor.
        """
        if not os.path.exists(self.database_path):
            return self._new_state(baseline_done=True)

        try:
            with open(self.database_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            logger.exception("[Epic Games] No se pudo leer el estado; se migrará sin anuncios viejos.")
            return self._new_state(baseline_done=False)

        if isinstance(data, list):
            legacy = {self._normalize_offer_id(item) for item in data if self._normalize_offer_id(item)}
            state = self._new_state(baseline_done=False)
            state["legacy_ids"] = sorted(legacy)
            logger.info(
                "[Epic Games] Migrando estado global antiguo: %d IDs; se aplicará línea base en el próximo escaneo.",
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

        logger.error("[Epic Games] Formato de estado desconocido; se usará línea base para evitar anuncios viejos.")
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
                logger.exception("[Epic Games] Error guardando el estado.")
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
            "[Epic Games] Migración: %d ofertas activas tomadas como línea base; no se anunciarán.",
            len(current_ids),
        )

    def _mark_delivered(self, guild_id, offer_id):
        with self._state_lock:
            guild_key = str(guild_id)
            self._state["delivered"].setdefault(guild_key, {})[offer_id] = datetime.now(timezone.utc).isoformat()
        if not self._save_state():
            logger.error("[Epic Games] Envío realizado pero no se pudo persistir el estado.")

    def _guild_has_delivery(self, guild_id, offer_id):
        with self._state_lock:
            return offer_id in self._state.get("delivered", {}).get(str(guild_id), {})

    def _is_legacy(self, offer_id):
        with self._state_lock:
            return offer_id in set(self._state.get("legacy_ids", []))

    def _find_channel(self, guild):
        for name in (
            self.notification_channel,
            "juegos-epic",
            "juegos epic",
            "juegos-gratis",
            "juegos gratis",
            "free-games",
        ):
            channel = discord.utils.get(guild.text_channels, name=name)
            if channel:
                return channel
        return None

    @commands.Cog.listener()
    async def on_ready(self):
        print("✅ El Cog 'Epic Games' se ha cargado correctamente.")
        print(f"   🎮 Monitorizando juegos 100% GRATIS en Epic Games Store")
        print(f"   📢 Canal de notificaciones: {self.notification_channel}")
        print(f"   ⏰ Escaneo automático cada {self.scan_interval_hours} hora(s)")
        print(f"   📊 {len(self.notificados)} juegos ya notificados previamente")
        print(f"   💡 Usa !epicfree para ver los juegos gratis actuales")
        
        await self.bot.wait_until_ready()
        await asyncio.sleep(5)
        print("[Epic Games] 🔍 Escaneo inicial al iniciar el bot...")
        await self._check_and_notify_games()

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
                if key and key not in todos_los_juegos:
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
                if key and key not in todos_los_juegos:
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

    async def get_epic_free_games(self):
        """Compatibilidad: devuelve solo la lista de juegos."""
        games, _ = await self._fetch_epic_free_games()
        return games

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
            if "epic" not in platform or status != "active":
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
            if not self._is_game_free_100(game):
                continue
            game_info = self._process_game_data(game)
            if not game_info:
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

    def cog_unload(self):
        self.epic_detector.cancel()

    async def _check_and_notify_games(self):
        """
        Escanea y entrega por servidor. El estado se registra solo después de un
        channel.send exitoso; un canal ausente o un fallo queda pendiente para
        el siguiente escaneo. El lock evita envíos duplicados si dos escaneos
        se solapan.
        """
        async with self._scan_lock:
            free_games, query_ok = await self._fetch_epic_free_games()
            if not query_ok:
                return

            self.juegos_actuales = free_games

            if not self._state.get("baseline_done"):
                self._apply_baseline(free_games)
                return

            if not free_games:
                logger.info("[Epic Games] ℹ️ No hay juegos 100% GRATIS disponibles en este momento.")
                return

            enviados = 0
            for game in free_games:
                offer_id = self._normalize_offer_id(game.get("id"))
                if not offer_id:
                    logger.warning("[Epic Games] ⚠️ Oferta sin ID; se omite: %s", game.get("title"))
                    continue
                if self._is_legacy(offer_id):
                    continue

                embed = await self.create_epic_embed(game)
                if not embed:
                    logger.error("[Epic Games] ❌ No se pudo construir el anuncio de %s; queda pendiente.", offer_id)
                    continue

                for guild in list(self.bot.guilds):
                    if self._guild_has_delivery(guild.id, offer_id):
                        continue

                    channel = self._find_channel(guild)
                    if not channel:
                        logger.warning(
                            "[Epic Games] ⚠️ No hay canal en %s; la oferta %s queda pendiente.",
                            guild.name,
                            offer_id,
                        )
                        continue

                    try:
                        await channel.send(
                            content="🎮 **¡NUEVO JUEGO 100% GRATIS EN EPIC GAMES!** @everyone",
                            embed=embed,
                        )
                    except Exception:
                        logger.exception(
                            "[Epic Games] ❌ Falló el envío de %s en %s; queda pendiente.",
                            offer_id,
                            guild.name,
                        )
                        continue

                    self._mark_delivered(guild.id, offer_id)
                    enviados += 1
                    logger.info(
                        "[Epic Games] ✅ Notificación enviada en %s -> %s",
                        guild.name,
                        channel.name,
                    )

            if enviados:
                logger.info("[Epic Games] ✅ %d envío(s) realizados en este escaneo.", enviados)
            else:
                logger.info("[Epic Games] ℹ️ Sin envíos nuevos; las ofertas pendientes se reintentarán.")

    @tasks.loop(hours=1)
    async def epic_detector(self):
        """
        Tarea periódica que busca nuevos juegos gratis cada hora
        """
        await self.bot.wait_until_ready()
        print("[Epic Games] 🔍 Escaneo automático cada hora...")
        await self._check_and_notify_games()

    def save_database(self):
        """Compatibilidad: guarda el estado per-servidor de forma atómica."""
        return self._save_state()

    @commands.command(name="epicfree", aliases=["epicgratis"], help="Muestra los juegos actualmente 100% GRATIS en Epic Games Store.")
    async def epic_free_games(self, ctx):
        """
        Comando principal para mostrar juegos gratis actuales.
        Es solo consulta: no marca ofertas como anunciadas.
        """
        async with ctx.typing():
            await ctx.send("🔍 Buscando juegos 100% GRATIS en Epic Games Store...")

            free_games, query_ok = await self._fetch_epic_free_games()

            if not query_ok:
                await ctx.send("❌ No pude consultar las fuentes de Epic en este momento.")
                return

            if not free_games:
                await ctx.send("🔍 Actualmente no hay juegos 100% GRATIS disponibles.")
                return

            await ctx.send(f"🎁 **¡{len(free_games)} juegos 100% GRATIS disponibles!**")

            for game in free_games:
                embed = await self.create_epic_embed(game)
                if embed:
                    await ctx.send(embed=embed)

    @commands.command(name="gpdebug", help="[DEBUG] Muestra juegos gratis de Epic desde GamerPower")
    async def gp_debug(self, ctx):
        """Comando de DEBUG para ver juegos de GamerPower"""
        async with ctx.typing():
            await ctx.send("🔍 Buscando juegos en GamerPower...")
            
            url = "https://www.gamerpower.com/api/giveaways"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=15) as response:
                    if response.status == 200:
                        data = await response.json()
                        
                        if isinstance(data, list) and data:
                            mensaje = "**📊 Juegos gratis en Epic según GamerPower:**\n\n"
                            contador = 0
                            
                            for game in data:
                                platform = game.get("platforms", "").lower()
                                if "epic" not in platform:
                                    continue
                                    
                                title = game.get("title", "Sin título")
                                status = game.get("status", "Unknown")
                                worth = game.get("worth", "N/A")
                                end_date = game.get("end_date", "N/A")
                                
                                contador += 1
                                mensaje += f"**{contador}.** {title}\n"
                                mensaje += f"   • Estado: {status}\n"
                                mensaje += f"   • Precio original: {worth}\n"
                                mensaje += f"   • Fin: {end_date}\n\n"
                                
                                if len(mensaje) > 1800:
                                    await ctx.send(mensaje)
                                    mensaje = ""
                            
                            if mensaje:
                                await ctx.send(mensaje)
                            
                            await ctx.send(f"✅ Total de juegos encontrados: {contador}")
                        else:
                            await ctx.send("❌ No se encontraron juegos en GamerPower")
                    else:
                        await ctx.send(f"❌ Error en GamerPower: {response.status}")


async def setup(bot):
    await bot.add_cog(EpicGames(bot))