import re
from datetime import timedelta

import discord
from discord.ext import commands


AGREEMENT = re.compile(r"\b(acuerdos?|decisiones|decisión|acordamos|decidimos|aprobado|quedamos en)\b", re.I)
TASK = re.compile(r"\b(tareas?|pendientes?|responsable|me encargo|hay que|falta|debo|voy a)\b", re.I)


def can_read(ctx):
    return all(ctx.channel.permissions_for(member).read_message_history
               for member in (ctx.author, ctx.guild.me))


async def digest(ctx, after, title, meeting=False):
    if not can_read(ctx):
        await ctx.send("Ambos necesitamos permiso para leer el historial de este canal.")
        return False
    groups = {"Posibles acuerdos": [], "Tareas y pendientes": [], "Mensajes destacados": []}
    if not meeting:
        groups["Menciones para ti"] = []
    authors = set()
    count = 0
    scanned = 0
    try:
        async for msg in ctx.channel.history(after=after, before=ctx.message, oldest_first=False,
                                             limit=None if meeting else 500):
            scanned += 1
            if msg.author.bot or not msg.content.strip() or msg.content.startswith("!"):
                continue
            count += 1
            authors.add(msg.author.id)
            text = " ".join(msg.clean_content.split())
            if not meeting and ctx.author in msg.mentions:
                group = "Menciones para ti"
            elif AGREEMENT.search(text):
                group = "Posibles acuerdos"
            elif TASK.search(text):
                group = "Tareas y pendientes"
            else:
                group = "Mensajes destacados"
            name = discord.utils.escape_markdown(msg.author.display_name)[:36]
            excerpt = discord.utils.escape_markdown(text[:135])
            if len(text) > 135:
                excerpt += "…"
            score = (msg.pinned, sum(r.count for r in msg.reactions), len(text[:135]))
            entries = groups[group]
            entries.append((score, msg.id, f"**{name}** · {excerpt} [ver]({msg.jump_url})"))
            entries.sort(reverse=True)
            del entries[3:]
    except discord.HTTPException:
        await ctx.send("No pude leer el historial. Inténtalo otra vez.")
        return False
    if not count:
        await ctx.send("No hubo mensajes de texto para incluir en este período.")
        return True
    description = f"{count} mensajes de texto de {len(authors)} participantes."
    if not meeting and scanned == 500:
        description += " Se revisaron los últimos 500 mensajes."
    embed = discord.Embed(title=title, description=description, color=discord.Color.blurple())
    for label, entries in groups.items():
        if entries:
            ordered = sorted(entries, key=lambda entry: entry[1])
            for index, (_, _, line) in enumerate(ordered):
                embed.add_field(name=label if index == 0 else "\u200b", value=line, inline=False)
    embed.set_footer(text="Selección por palabras clave, mensajes fijados y reacciones · Hasta 3 por sección")
    await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    return True


@commands.command()
@commands.guild_only()
@commands.max_concurrency(1, per=commands.BucketType.channel)
async def resumen(ctx, periodo="24h"):
    """Destaca mensajes del canal. Ejemplo: !resumen 2h."""
    match = re.fullmatch(r"([1-9]\d{0,4})([mhd])", periodo.lower())
    if not match:
        return await ctx.send("Usa **!resumen 30m**, **!resumen 24h** o **!resumen 7d**.")
    minutes = int(match[1]) * {"m": 1, "h": 60, "d": 1440}[match[2]]
    if minutes > 10080:
        return await ctx.send("El máximo es 7 días.")
    await digest(ctx, ctx.message.created_at - timedelta(minutes=minutes), f"Resumen · {periodo}")
