from discord.ext import commands

from Resumen import can_read, digest


sessions = {}


@commands.command()
@commands.guild_only()
async def reunion(ctx):
    """Abre una reunión de texto en este canal."""
    if not can_read(ctx):
        return await ctx.send("Ambos necesitamos permiso para leer el historial de este canal.")
    if ctx.channel.id in sessions:
        return await ctx.send("Ya hay una reunión abierta aquí. Usa **!terminar** para cerrarla.")
    sessions[ctx.channel.id] = (ctx.author.id, ctx.message)
    try:
        await ctx.send("Reunión de texto iniciada. Escriban aquí. Usen **Acuerdo:** y **Tarea:** para destacar puntos. Cierren con **!terminar**.")
    except Exception:
        sessions.pop(ctx.channel.id, None)
        raise


@commands.command()
@commands.guild_only()
@commands.max_concurrency(1, per=commands.BucketType.channel)
async def terminar(ctx):
    """Publica el acta de la reunión de texto del canal."""
    session = sessions.get(ctx.channel.id)
    if not session:
        return await ctx.send("No hay una reunión abierta en este canal.")
    owner, start = session
    if ctx.author.id != owner and not ctx.channel.permissions_for(ctx.author).manage_messages:
        return await ctx.send("Puede cerrarla quien la inició o un moderador del canal.")
    if await digest(ctx, start, "Acta de reunión", meeting=True):
        sessions.pop(ctx.channel.id, None)
