import asyncio
import calendar
import logging
from datetime import datetime, timezone
import random
import sqlite3

import discord
from discord.ext import commands, tasks

from .Games import current_score, set_score, transaction


def completed_months(start, today):
    months = (today.year - start.year) * 12 + today.month - start.month
    day = min(start.day, calendar.monthrange(today.year, today.month)[1])
    return months - int(today.day < day)


def pending_anniversaries():
    today = datetime.now().date()
    pending = []
    with transaction() as db:
        rows = db.execute("""
            SELECT id, servidor, canal, usuario1, usuario2, inicio, ultimo_mes
            FROM matrimonios WHERE fin IS NULL
        """)
        for mid, server, channel, first, second, since, last in rows:
            start = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).astimezone().date()
            months = completed_months(start, today)
            if months > last:
                pending.append((mid, server, channel, first, second, months))
    return pending


def mark_anniversary(mid, months):
    with transaction() as db:
        db.execute("UPDATE matrimonios SET ultimo_mes=? WHERE id=? AND ultimo_mes<?", (months, mid, months))


def anniversary_text(first, second, months, bot_id):
    years, remaining = divmod(months, 12)
    parts = []
    if years:
        parts.append("1 año" if years == 1 else f"{years} años")
    if remaining:
        parts.append("1 mes" if remaining == 1 else f"{remaining} meses")
    duration = " y ".join(parts)
    if bot_id in (first, second):
        partner = second if first == bot_id else first
        line = random.choice((
            "Miku guardó el último alfajor para compartirlo contigo. 💗",
            "¡B-baka! Claro que me acordé… marqué el día con un corazón. 🌸",
            "Hoy elijo yo la cita. ¡Helado y una peli contigo! 🍦",
        ))
        return f"💍 <@{partner}>, ¡hoy cumplimos **{duration}** de matrimonio! {line}"
    line = random.choice((
        "Miku todavía guarda una foto de la boda y un pedacito de torta. 🍰",
        "¡Que alguien ponga la canción del primer baile! 💃",
        "Miku brinda por ustedes. ¡Que nunca falten las risas ni las papitas compartidas! 🥂",
    ))
    return f"💕 <@{first}> y <@{second}> llevan **{duration}** de matrimonio. {line}"


@tasks.loop(minutes=15)
async def anniversaries(bot):
    await bot.wait_until_ready()
    try:
        pending = await asyncio.to_thread(pending_anniversaries)
    except sqlite3.Error:
        logging.exception("Error consultando aniversarios")
        return
    for mid, server, channel_id, first, second, months in pending:
        guild = bot.get_guild(server)
        if not guild:
            continue
        channel = guild.get_channel_or_thread(channel_id) if channel_id else guild.system_channel
        if not channel:
            continue
        try:
            current = await asyncio.to_thread(marriage, server, first)
            if not current or current[0] != mid:
                continue
            await channel.send(
                anniversary_text(first, second, months, bot.user.id),
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(first), discord.Object(second)]),
            )
            await asyncio.to_thread(mark_anniversary, mid, months)
        except (discord.HTTPException, sqlite3.Error):
            logging.exception("Error procesando el aniversario %s", mid)


def active(db, server, user):
    return db.execute("""
        SELECT id, CASE WHEN usuario1=? THEN usuario2 ELSE usuario1 END, inicio
        FROM matrimonios WHERE servidor=? AND fin IS NULL AND ? IN (usuario1, usuario2)
    """, (user, server, user)).fetchone()


def marriage(server, user):
    with transaction() as db:
        return active(db, server, user)


def marry(server, first, second, channel=None):
    pair = (server, *sorted((first, second)))
    with transaction() as db:
        if active(db, server, first) or active(db, server, second):
            return False
        current_score(db, pair)
        db.execute("INSERT INTO matrimonios (servidor, usuario1, usuario2, canal) VALUES (?, ?, ?, ?)", (*pair, channel))
        return True


def propose_miku(server, user, bot_id, channel=None):
    with transaction() as db:
        spouse = active(db, server, bot_id)
        if spouse:
            if spouse[1] == user:
                return "¡Pero si ya nos casamos, amor! ¿Querés otra torta? 💗"
            return f"¡Miku ya está casada con <@{spouse[1]}>! Respeta mi matrimonio. 😤"
        if active(db, server, user):
            return "¡Ya tienes pareja! Miku no se mete en matrimonios ajenos."
        row = db.execute("SELECT porcentaje FROM miku WHERE servidor=? AND usuario=?", (server, user)).fetchone()
        score = row[0] if row else 0
        if score < 40:
            return "¿Casarme contigo? ¡Si Miku apenas te conoce! 😳"
        if score < 70:
            return "Miku te quiere como amigo… por ahora. 🌷"
        if score < 90:
            return "¡¿M-matrimonio?! ¡Pero si todavía ni hemos tenido nuestra primera cita, baka! >_<"
        if score < 100 and random.random() >= 0.15:
            return "Miku casi dice que sí… dame un poquito más de tiempo. 💕"
        pair = (server, *sorted((user, bot_id)))
        db.execute("INSERT INTO matrimonios (servidor, usuario1, usuario2, canal) VALUES (?, ?, ?, ?)", (*pair, channel))
        return f"💍 ¡Sí, acepto, <@{user}>! Miku lleva mucho tiempo esperando que le preguntaras esto… 💗"


def divorce(server, user, marriage_id, bot_id=None):
    with transaction() as db:
        row = db.execute("""
            UPDATE matrimonios SET fin=CURRENT_TIMESTAMP
            WHERE servidor=? AND id=? AND fin IS NULL AND ? IN (usuario1, usuario2)
            RETURNING usuario1, usuario2
        """, (server, marriage_id, user)).fetchone()
        if row is None:
            return None
        pair = (server, *row)
        if bot_id in row:
            old = db.execute("SELECT porcentaje FROM miku WHERE servidor=? AND usuario=?",
                             (server, user)).fetchone()[0]
            new = max(0, old - 20)
            db.execute("UPDATE miku SET porcentaje=? WHERE servidor=? AND usuario=?", (new, server, user))
            return old, new
        old = current_score(db, pair)
        new = max(0, old - 20)
        set_score(db, pair, new)
        return old, new


def ranking(server, bot_id):
    with transaction() as db:
        return db.execute("""
            SELECT m.usuario1, m.usuario2,
                   CASE WHEN ? IN (m.usuario1, m.usuario2) THEN k.porcentaje ELSE r.porcentaje END AS score
            FROM matrimonios m
            LEFT JOIN relaciones r USING (servidor, usuario1, usuario2)
            LEFT JOIN miku k ON k.servidor=m.servidor
                AND k.usuario=CASE WHEN m.usuario1=? THEN m.usuario2 ELSE m.usuario1 END
            WHERE m.servidor=? AND m.fin IS NULL ORDER BY score DESC, m.id LIMIT 10
        """, (bot_id, bot_id, server)).fetchall()


class Decision(discord.ui.View):
    def __init__(self, ctx, partner, marriage_id=None):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.partner = partner
        self.marriage_id = marriage_id
        self.lock = asyncio.Lock()
        if marriage_id:
            self.accept.label = "Confirmar divorcio"
            self.accept.style = discord.ButtonStyle.danger
            self.reject.label = "Cancelar"

    async def interaction_check(self, interaction):
        owner = self.ctx.author.id if self.marriage_id else self.partner
        if interaction.user.id == owner:
            return True
        await interaction.response.send_message("Esta decisión le corresponde a otra persona.", ephemeral=True)
        return False

    async def resolve(self, interaction, accept):
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            server = self.ctx.guild.id
            author = self.ctx.author.id
            couple = f"<@{author}> y <@{self.partner}>"
            try:
                if not accept:
                    text = "Divorcio cancelado." if self.marriage_id else "La propuesta fue rechazada."
                elif self.marriage_id:
                    changed = await asyncio.to_thread(divorce, server, author, self.marriage_id, self.ctx.bot.user.id)
                    if changed:
                        old, new = changed
                        text = f"💔 {couple} se divorciaron. Compatibilidad **{old} % → {new} %**."
                    else:
                        text = "Ese matrimonio ya terminó."
                elif await asyncio.to_thread(marry, server, author, self.partner, self.ctx.channel.id):
                    text = f"💍 ¡{couple} se casaron! Miku se pide el primer pedazo de torta. 🍰"
                else:
                    text = "La propuesta caducó porque alguien ya está casado."
            except sqlite3.Error:
                await interaction.followup.send("No pude guardar el cambio. Inténtalo de nuevo.", ephemeral=True)
                return
            self.stop()
            await interaction.edit_original_response(content=text, view=None,
                                                     allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Aceptar", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        await self.resolve(interaction, True)

    @discord.ui.button(label="Rechazar")
    async def reject(self, interaction, button):
        await self.resolve(interaction, False)

    async def on_timeout(self):
        async with self.lock:
            try:
                await self.message.edit(content="Se agotó el tiempo para responder.", view=None)
            except discord.HTTPException:
                pass


@commands.command(ignore_extra=False)
@commands.guild_only()
async def casarse(ctx, usuario: discord.Member):
    """Propón matrimonio a otro miembro del servidor."""
    if usuario.id == ctx.bot.user.id:
        message = await asyncio.to_thread(propose_miku, ctx.guild.id, ctx.author.id, usuario.id, ctx.channel.id)
        return await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
    if usuario.bot or usuario.id == ctx.author.id:
        return await ctx.send("Elige a otra persona del servidor.")
    for member in (ctx.author, usuario):
        if await asyncio.to_thread(marriage, ctx.guild.id, member.id):
            return await ctx.send("Uno de los dos ya tiene un matrimonio activo en este servidor.")
    view = Decision(ctx, usuario.id)
    view.message = await ctx.send(
        f"💍 {usuario.mention}, ¿quieres casarte con {ctx.author.mention}? Tienes dos minutos para decidir.",
        view=view, allowed_mentions=discord.AllowedMentions(users=[usuario]),
    )


@casarse.error
async def proposal_error(ctx, error):
    if isinstance(error, commands.UserInputError):
        return await ctx.send("Usa `!casarse @persona`.")
    raise error


@commands.command(aliases=["divorciarse"])
@commands.guild_only()
async def divorcio(ctx):
    """Confirma o cancela tu divorcio."""
    row = await asyncio.to_thread(marriage, ctx.guild.id, ctx.author.id)
    if not row:
        return await ctx.send("No tienes un matrimonio activo en este servidor.")
    view = Decision(ctx, row[1], row[0])
    view.message = await ctx.send(
        f"¿Quieres divorciarte de <@{row[1]}>? Perderán **20 puntos** de compatibilidad (mínimo 0 %).",
        view=view, allowed_mentions=discord.AllowedMentions.none(),
    )


@commands.command(aliases=["rankingparejas"])
@commands.guild_only()
async def parejas(ctx):
    """Muestra los diez matrimonios con mayor compatibilidad."""
    rows = await asyncio.to_thread(ranking, ctx.guild.id, ctx.bot.user.id)
    if not rows:
        return await ctx.send("Todavía no hay matrimonios en el servidor. Prueba `!casarse @persona`.")
    lines = [f"**{rank}.** <@{a}> 💞 <@{b}> · **{score} %**"
             for rank, (a, b, score) in enumerate(rows, 1)]
    await ctx.send(embed=discord.Embed(title="💍 Ranking de parejas", description="\n".join(lines),
                                       color=0xE875A5))
