import os
from pathlib import Path

import discord
from webserver import keep_alive
from discord.ext import commands
from dotenv import load_dotenv
import Resumen
import Chat
import Reuniones
from Games import Games, Perfiles, Matrimonios


intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = False


class MikuBot(commands.Bot):
    async def setup_hook(self):
        await self.load_extension("ofertas.Ofertas")


bot = MikuBot(command_prefix="!", intents=intents)
Chat.register(bot)
bot.add_command(Resumen.resumen)
bot.add_command(Reuniones.reunion)
bot.add_command(Reuniones.terminar)
bot.add_command(Games.shipp)
bot.add_command(Games.reshipp)
bot.add_command(Games.gustos)
bot.add_command(Games.flirt)
bot.add_command(Perfiles.avatar)
bot.add_command(Perfiles.perfil)
bot.add_command(Matrimonios.casarse)
bot.add_command(Matrimonios.divorcio)
bot.add_command(Matrimonios.parejas)


@bot.event
async def on_ready():
    if not Matrimonios.anniversaries.is_running():
        Matrimonios.anniversaries.start(bot)
    print(f"Bot conectado como {bot.user}. Usa !ping para probarlo.", flush=True)


@bot.command()
async def ping(ctx):
    await ctx.send("¡Pong! Estoy en línea.")


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("Falta DISCORD_TOKEN. Configúralo en el archivo .env.")
    if os.getenv("RENDER") and Games.backend() != "supabase":
        raise SystemExit("Configura MIKU_DB=supabase en Render.")
    if Games.backend() == "supabase":
        with Games.transaction() as db:
            db.execute("SELECT 1 FROM perfiles LIMIT 1")
    if os.getenv("RENDER") or os.getenv("PORT"):
        with keep_alive(bot):
            bot.run(token)
    else:
        bot.run(token)


if __name__ == "__main__":
    main()
