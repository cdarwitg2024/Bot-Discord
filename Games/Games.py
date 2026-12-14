import asyncio
import logging
import random
import sqlite3
from .postgres import backend, postgres_transaction
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path

import discord
from discord.ext import commands


DATABASE = Path(__file__).with_name("relaciones.db")
REACTIONS = (
    (0, "💀 Enemigos naturales"),
    (24, "💔 Mejor ni intentarlo"),
    (49, "😬 Amigos y gracias"),
    (74, "💕 Hay química"),
    (99, "💖 El destino los quiere juntos"),
    (100, "💍 Almas gemelas"),
)


@contextmanager
def transaction():
    if backend() == "supabase":
        with postgres_transaction() as db:
            yield db
        return
    with sqlite_transaction() as db:
        yield db


@contextmanager
def sqlite_transaction():
    with closing(sqlite3.connect(DATABASE)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        ensure_tables(db)
        yield db


def ensure_tables(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS miku (
            servidor INTEGER, usuario INTEGER, porcentaje INTEGER NOT NULL,
            PRIMARY KEY (servidor, usuario)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS matrimonios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            servidor INTEGER NOT NULL, usuario1 INTEGER NOT NULL, usuario2 INTEGER NOT NULL,
            inicio TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, fin TEXT,
            CHECK (usuario1 < usuario2)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS relaciones (
            servidor INTEGER NOT NULL,
            usuario1 INTEGER NOT NULL,
            usuario2 INTEGER NOT NULL CHECK (usuario2 > usuario1),
            porcentaje INTEGER NOT NULL CHECK (porcentaje BETWEEN 0 AND 100),
            PRIMARY KEY (servidor, usuario1, usuario2)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS gustos (
            servidor INTEGER, usuario INTEGER, gusto TEXT,
            PRIMARY KEY (servidor, usuario, gusto)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS aciertos (
            servidor INTEGER, autor INTEGER, destino INTEGER, gusto TEXT, veces INTEGER,
            PRIMARY KEY (servidor, autor, destino, gusto)
        )
    """)
    if "etiqueta" not in {row[1] for row in db.execute("PRAGMA table_info(gustos)")}:
        db.execute("ALTER TABLE gustos ADD COLUMN etiqueta TEXT")
    columns = {row[1] for row in db.execute("PRAGMA table_info(matrimonios)")}
    if "canal" not in columns:
        db.execute("ALTER TABLE matrimonios ADD COLUMN canal INTEGER")
    if "ultimo_mes" not in columns:
        db.execute("ALTER TABLE matrimonios ADD COLUMN ultimo_mes INTEGER NOT NULL DEFAULT 0")
    db.execute("""
        CREATE TABLE IF NOT EXISTS perfiles (
            servidor INTEGER NOT NULL, usuario INTEGER NOT NULL,
            nombre TEXT NOT NULL, bio TEXT NOT NULL, revision INTEGER NOT NULL,
            PRIMARY KEY (servidor, usuario)
        )
    """)


def current_score(db, pair):
    row = db.execute(
        "SELECT porcentaje FROM relaciones WHERE servidor=? AND usuario1=? AND usuario2=?",
        pair,
    ).fetchone()
    if row:
        return row[0]
    score = random.randint(0, 100)
    db.execute("INSERT INTO relaciones VALUES (?, ?, ?, ?)", (*pair, score))
    return score


def set_score(db, pair, score):
    db.execute(
        "UPDATE relaciones SET porcentaje=? WHERE servidor=? AND usuario1=? AND usuario2=?",
        (score, *pair),
    )


def compatibility(guild_id, first_id, second_id, reroll=False):
    pair = (guild_id, *sorted((first_id, second_id)))
    with transaction() as db:
        score = current_score(db, pair)
        if reroll:
            score = (score + random.randint(1, 100)) % 101
            set_score(db, pair, score)
        return score


def normalize(text):
    text = unicodedata.normalize("NFC", " ".join(text.casefold().split()))
    return text.translate(str.maketrans("áéíóúü", "aeiouu"))


def save_like(server, user, item):
    with transaction() as db:
        return db.execute(
            "INSERT INTO gustos (servidor, usuario, gusto, etiqueta) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (server, user, normalize(item), " ".join(item.split())),
        ).rowcount


SPECIAL_GIFTS = {
    "Pene": (5, "{x} le dio Pene a {y}. 🍆"),
    "Flor Delicada": (2, "{x} le regaló una Flor Delicada a {y}. ¡Hasta le escribió una cartita! 🌷"),
    "Flor Marchita": (-20, "{x} le dio una Flor Marchita a {y}. ¿La sacaste del basurero, comadre? 🥀"),
    "Semen": (1, "{x} le dio Semen a {y}."),
    "Uñas": (-5, "{x} le regaló Uñas a {y}. ¡Eran los recortes de ayer! 💅"),
    "Hamburguesa con Queso": (3, "{x} le llevó una Hamburguesa con Queso a {y}. ¡Con papitas y todo! 🍔"),
    "Una Ensalada": (-99, "{x} le dio una ensalada a {y}. Se volvió lesbiana, comadre. 🥗"),
    "Plata": (None, "{x} le dio Plata a {y}. {suerte} 💸"),
    "Alfajor": (2, "{x} compartió su último Alfajor con {y}. Eso sí es amor. 🍫"),
    "Un ramo de Flores": (5, "{x} llegó con un ramo de flores para {y}. ¡Se puso romántica la cosa! 💐"),
    "El oyo": (1, "{x} le prestó el oyo a {y}. 🍑"),
}
SPECIAL_KEYS = {normalize(label): effect for label, effect in SPECIAL_GIFTS.items()}
EXTRA_DIALOGUES = {
    "pene": (
        "{x} le llevó Pene a {y} con un moñito. ¿Quién envolvió eso? 🍆",
        "{x} le regaló Pene a {y}. ¡Y pidió boleta de cambio! 🍆",
    ),
    "flor delicada": (
        "{x} le dejó una flor en la mochila a {y}. La nota decía «¿Vamos por un helado?» 🌷",
        "{y} guardó la flor que le dio {x} entre las páginas de su libro favorito. 🌸",
    ),
    "flor marchita": (
        "{x} le entregó una Flor Marchita a {y}. Se le cayó el último pétalo en plena declaración. 🥀",
        "{y} miró la flor de {x} y preguntó «¿Cuánto rato llevabas esperando para invitarme a salir?» 🥀",
    ),
    "uñas": (
        "{x} le dio a {y} una cajita de terciopelo. Parecía un anillo… eran uñas. 💅",
        "{y} abrió el sobre de {x}. Diez uñas y ni una carta. 😭",
    ),
    "hamburguesa con queso": (
        "{x} invitó a {y} a comer hamburguesas con queso. ¡Ya están compartiendo las papas! 🍟",
        "{y} encontró un corazón de kétchup en la hamburguesa con queso que le preparó {x}. 🍔",
    ),
    "alfajor": (
        "{x} le guardó a {y} la mitad más grande del alfajor. Miku vio todo. 👀",
        "{y} mordió el alfajor de {x} y preguntó «¿Mañana a la misma hora?» 🍫",
    ),
    "un ramo de flores": (
        "{x} apareció con un ramo tan grande que {y} tuvo que apartar las flores para verle la cara. 💐",
        "{y} sacó una flor del ramo de {x} y se la puso detrás de la oreja. 🌹",
    ),
}


MIKU_LIKES = {"alfajor", "flor delicada", "un ramo de flores", "helado", "chocolate", "musica", "peluche"}
MIKU_STAGES = (
    (19, "Fría y distante", "Miku lo acepta… pero no te hagas ilusiones. 😒", "¿En serio? Miku te devuelve eso. 😑"),
    (39, "Desconfiada", "¿Cómo sabías que a Miku le gusta eso? Sospechoso… 👀", "Miku sabía que algo tramabas. >_<"),
    (59, "Amigable", "¡Awww! Te acordaste de lo que le gusta a Miku :3", "Casi, casi… Miku te da otra oportunidad. 😅"),
    (79, "Cariñosa", "¡Le encanta! Ven, Miku te debe un abrazo. 💕", "Miku prefiere que te quedes un ratito con ella. 🥺"),
    (99, "Enamorada", "¡B-baka! ¿Cómo sabes hacer tan feliz a Miku? (*////▽////*)", "Miku te quiere mucho, pero eso… mejor guárdalo. 😳"),
    (100, "Completamente enamorada", "¡Miku te adora! ¿Le das un besito? 💗", "Miku se queda contigo antes que con eso. 💗"),
)


def miku_score(server, user, item=None, bot_id=None):
    # El progreso de Miku es independiente de los ships aleatorios anteriores.
    with transaction() as db:
        if item is not None:
            from .Matrimonios import active
            spouse = active(db, server, bot_id)
            if spouse and spouse[1] != user:
                return None
        row = db.execute("SELECT porcentaje FROM miku WHERE servidor=? AND usuario=?",
                         (server, user)).fetchone()
        old = row[0] if row else 0
        if item is None:
            return old
        key = normalize(item)
        liked = key in MIKU_LIKES
        penalty = {"una ensalada": -99, "flor marchita": -20, "uñas": -5}
        change = 2 if liked else penalty.get(key, -3)
        score = max(0, min(100, old + change))
        divorced = bool(spouse and score < 30)
        if divorced:
            db.execute("UPDATE matrimonios SET fin=CURRENT_TIMESTAMP WHERE id=?", (spouse[0],))
            score = max(0, score - 20)
        db.execute("INSERT INTO miku VALUES (?, ?, ?) ON CONFLICT (servidor, usuario) DO UPDATE SET porcentaje=excluded.porcentaje", (server, user, score))
        return old, score, liked, divorced


def miku_stage(score):
    return next(stage for stage in MIKU_STAGES if score <= stage[0])


def gift_options(server):
    with transaction() as db:
        rows = db.execute(
            "SELECT gusto, MIN(etiqueta) FROM gustos WHERE servidor=? GROUP BY gusto ORDER BY gusto",
            (server,),
        )
        custom = [label or key.title() for key, label in rows if key not in SPECIAL_KEYS]
        return list(SPECIAL_GIFTS) + custom


def apply_flirt(server, author, target, item):
    pair = (server, *sorted((author, target)))
    key = normalize(item)
    with transaction() as db:
        if key in SPECIAL_KEYS:
            change, _ = SPECIAL_KEYS[key]
            if change is None:
                change = random.choice((-1, 1)) * random.randint(1, 5)
            old = current_score(db, pair)
            score = max(0, min(100, old + change))
            set_score(db, pair, score)
            return old, score, change > 0
        count, match = db.execute(
            "SELECT COUNT(*), MAX(CASE WHEN gusto=? THEN 1 ELSE 0 END) FROM gustos WHERE servidor=? AND usuario=?",
            (key, server, target),
        ).fetchone()
        if not count:
            return None
        old = current_score(db, pair)
        change = -2
        if match:
            hits = db.execute("""
                INSERT INTO aciertos VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(servidor, autor, destino, gusto)
                DO UPDATE SET veces=aciertos.veces+1 RETURNING veces
            """, (server, author, target, key)).fetchone()[0]
            change = 5 if hits == 1 else 2 if hits == 2 else 1
        score = max(0, min(100, old + change))
        set_score(db, pair, score)
        return old, score, bool(match)


@commands.command()
@commands.guild_only()
async def gustos(ctx, *, gusto=""):
    """Guarda un gusto personal. Ejemplo: !gustos helado de chocolate."""
    if not 1 <= len(gusto.strip()) <= 80:
        return await ctx.send("Escribe un gusto de hasta 80 caracteres, por ejemplo `!gustos helado`.")
    added = await asyncio.to_thread(save_like, ctx.guild.id, ctx.author.id, gusto)
    await ctx.send("💌 ¡Anotado! Ya pueden intentar conquistarte." if added else "Ya tenía ese gusto anotado.")


async def flirt_message(ctx, usuario, detalle):
    if usuario.id == ctx.bot.user.id:
        result = await asyncio.to_thread(miku_score, ctx.guild.id, ctx.author.id, detalle, usuario.id)
        if result is None:
            return "💍 Miku ya está casada. ¡Respeta mi matrimonio, sinvergüenza! 😤"
        old, score, liked, divorced = result
        if divorced:
            return (
                f"💔 {ctx.author.mention}, bajamos del 30 %. Miku se quita el anillo… "
                "Hasta aquí llegamos. Me llevo al peluche. 🧸\n"
                f"Divorcio automático · **{old} % → {score} %** (incluye la penalización de 20 puntos, mínimo 0 %)."
            )
        _, mood, positive, negative = miku_stage(score)
        line = positive if liked else negative
        if normalize(detalle) == "alfajor" and score <= 19:
            line = "¿Un alfajor? Bueno… Miku lo aceptará porque tiene hambre. 😒"
        elif normalize(detalle) == "alfajor" and score == 100:
            line = "Miku quiere compartirlo contigo… pero tienes que darle un besito primero. 💗"
        return (
            f"{ctx.author.mention} le ofrece **{discord.utils.escape_markdown(detalle)}** a Miku.\n"
            f"**Miku:** {line}\n{mood} · **{old} % → {score} %** ({score-old:+d} puntos)"
        )
    result = await asyncio.to_thread(apply_flirt, ctx.guild.id, ctx.author.id, usuario.id, detalle)
    if result is None:
        return "Esa persona aún no ha guardado gustos. Puede empezar con `!gustos helado`."
    old, score, match = result
    key = normalize(detalle)
    special = SPECIAL_KEYS.get(key)
    if special:
        _, dialogue = special
        dialogue = random.choice((dialogue, *EXTRA_DIALOGUES.get(key, ())))
        luck = ""
        if key == "plata":
            if match:
                luck = random.choice(("¡Alcanzó para la cita!", "¡Justo lo que faltaba para dos entradas al cine!"))
            else:
                luck = "¡Eran billetes del Monopoly!"
        scene = dialogue.format(
            x=ctx.author.mention, y=usuario.mention,
            suerte=luck,
        )
        return f"{scene}\nCompatibilidad **{old} % → {score} %** ({score-old:+d} puntos)"
    gift = discord.utils.escape_markdown(detalle)
    reactions = (
        ("¡Justo lo que le gusta! Se le escapa una sonrisa. 💗",
         "«¿Cómo sabías que me encanta?» Miku ya está eligiendo vestido. 💍",
         "¡Le brillaron los ojos! Alguien estuvo prestando atención. 💕")
        if match else
        ("Sonríe por cortesía… prueba con otro detalle. 💔",
         "«¿Trajiste el ticket de cambio?» Ay, comadre. 😬",
         "Se hizo un silencio tan largo que Miku revisó el wifi. 🫠")
    )
    scene = random.choice(reactions)
    return (
        f"{ctx.author.mention} sorprende a {usuario.mention} con **{gift}**.\n{scene}\n"
        f"Compatibilidad **{old} % → {score} %** ({score-old:+d} puntos)"
    )


class FlirtMenu(discord.ui.View):
    def __init__(self, ctx, target, gifts):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.target = target
        self.gifts = gifts
        self.page = 0
        self.used = False
        if target:
            self.remove_item(self.person)
        if len(gifts) <= 25:
            self.remove_item(self.previous)
            self.remove_item(self.next_page)
        self.refresh()

    def refresh(self):
        start = self.page * 25
        self.gift.options = [
            discord.SelectOption(label=item, value=str(index))
            for index, item in enumerate(self.gifts[start:start + 25], start)
        ]
        self.gift.disabled = self.target is None
        self.previous.disabled = start == 0
        self.next_page.disabled = start + 25 >= len(self.gifts)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Abre tu propio menú con `!flirt`.", ephemeral=True)
            return False
        return True

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="¿A quién quieres conquistar?", row=0)
    async def person(self, interaction, select):
        user = select.values[0]
        if user.id == self.ctx.author.id or (user.bot and user.id != self.ctx.bot.user.id):
            return await interaction.response.send_message("Elige a otra persona del servidor.", ephemeral=True)
        self.target = user
        self.remove_item(select)
        self.refresh()
        await interaction.response.edit_message(content=f"💌 Elige un detalle para {user.mention}.",
                                                view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.select(placeholder="🎁 Elige un detalle", row=1)
    async def gift(self, interaction, select):
        if self.used or self.target is None:
            return
        self.used = True
        self.stop()
        item = self.gifts[int(select.values[0])]
        await interaction.response.defer()
        try:
            message = await flirt_message(self.ctx, self.target, item)
        except sqlite3.Error:
            logging.exception("Error al guardar el coqueteo")
            message = "No pude guardar el intento. Vuelve a usar `!flirt`."
        await interaction.edit_original_response(content=message, view=None,
                                                 allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Anterior", row=2)
    async def previous(self, interaction, button):
        self.page = max(0, self.page - 1)
        self.refresh()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Siguiente", row=2)
    async def next_page(self, interaction, button):
        self.page = min((len(self.gifts) - 1) // 25, self.page + 1)
        self.refresh()
        await interaction.response.edit_message(view=self)

    async def on_timeout(self):
        try:
            await self.message.edit(content="Este menú expiró. Usa `!flirt` para abrir otro.", view=None)
        except discord.HTTPException:
            pass


@commands.command(aliases=["coquetear"])
@commands.guild_only()
async def flirt(ctx, usuario: discord.Member = None, *, detalle: str = ""):
    """Elige una persona y un detalle o escribe !flirt @persona helado."""
    if usuario and (usuario.id == ctx.author.id or (usuario.bot and usuario.id != ctx.bot.user.id)):
        return await ctx.send("Elige a otra persona del servidor.")
    if detalle:
        if not usuario or not 1 <= len(detalle.strip()) <= 80:
            return await ctx.send("Usa `!flirt @persona` y un detalle de hasta 80 caracteres.")
        message = await flirt_message(ctx, usuario, detalle)
        return await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
    gifts = await asyncio.to_thread(gift_options, ctx.guild.id)
    if not gifts:
        return await ctx.send("Todavía no hay detalles. Agrega uno con `!gustos Helado`.")
    menu = FlirtMenu(ctx, usuario, gifts)
    prompt = f"Elige un detalle para {usuario.mention}." if usuario else "¿A quién quieres conquistar?"
    menu.message = await ctx.send(f"💌 {prompt}", view=menu, allowed_mentions=discord.AllowedMentions.none())


async def show_pair(ctx, first, second, reroll=False):
    if first.id == second.id:
        return await ctx.send("Elige a dos personas distintas para el ship 💕")
    try:
        with_miku = ctx.bot.user.id in (first.id, second.id)
        if with_miku:
            if reroll:
                return await ctx.send("¡A Miku se la conquista con detalles! Usa `!flirt` para subir la relación. 💕")
            partner = second if first.id == ctx.bot.user.id else first
            score = await asyncio.to_thread(miku_score, ctx.guild.id, partner.id)
        else:
            score = await asyncio.to_thread(compatibility, ctx.guild.id, first.id, second.id, reroll)
    except sqlite3.Error:
        logging.exception("Error al consultar la compatibilidad")
        return await ctx.send("No pude acceder a las relaciones. Inténtalo de nuevo.")
    reaction = next(text for limit, text in REACTIONS if score <= limit)
    if with_miku:
        reaction = f"🌸 Miku · {miku_stage(score)[1]}"
    filled = round(score / 10)
    bar = "🩷" * filled + "🤍" * (10 - filled)
    card = discord.Embed(
        title=f"Compatibilidad · {score} %",
        description=f"{first.mention} 💞 {second.mention}\n\n{bar}\n\n**{reaction}**",
        color=discord.Color.magenta(),
    )
    card.set_author(name=first.display_name, icon_url=first.display_avatar.url)
    card.set_thumbnail(url=second.display_avatar.url)
    await ctx.send(embed=card, allowed_mentions=discord.AllowedMentions.none())


@commands.command(ignore_extra=False)
@commands.guild_only()
async def shipp(ctx, usuario: discord.Member, pareja: discord.Member = None):
    """Consulta tu compatibilidad con alguien o menciona a dos personas."""
    if pareja is None:
        await show_pair(ctx, ctx.author, usuario)
    else:
        await show_pair(ctx, usuario, pareja)


@commands.command(ignore_extra=False)
@commands.guild_only()
async def reshipp(ctx, usuario: discord.Member):
    """Genera y guarda un nuevo porcentaje entre tú y la persona mencionada."""
    await show_pair(ctx, ctx.author, usuario, reroll=True)


@shipp.error
@reshipp.error
@flirt.error
@gustos.error
async def usage(ctx, error):
    if isinstance(error, commands.CommandInvokeError) and isinstance(error.original, sqlite3.Error):
        await ctx.send("No pude acceder a las relaciones. Inténtalo de nuevo.")
    elif isinstance(error, commands.UserInputError) and ctx.command.name == "flirt":
        await ctx.send("Usa `!flirt @persona helado`.")
    elif isinstance(error, commands.UserInputError):
        await ctx.send("Usa `!shipp @persona`, `!shipp @persona1 @persona2` o `!reshipp @persona`.")
    elif isinstance(error, commands.NoPrivateMessage):
        await ctx.send("Los ships se consultan en un servidor.")
    else:
        raise error
