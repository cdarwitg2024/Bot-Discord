import asyncio
import random
import sqlite3
from dataclasses import dataclass

import discord
from discord.ext import commands

from .Games import normalize, transaction
from .Matrimonios import marriage


@dataclass
class Profile:
    name: str
    bio: str
    likes: dict[str, str]
    revision: int = 0


def read_profile(db, server, user):
    row = db.execute(
        "SELECT nombre, bio, revision FROM perfiles WHERE servidor=? AND usuario=?",
        (server, user),
    ).fetchone()
    likes = dict(db.execute(
        "SELECT gusto, COALESCE(etiqueta, gusto) FROM gustos WHERE servidor=? AND usuario=? ORDER BY gusto",
        (server, user),
    ))
    name, bio, revision = row or ("", "", 0)
    return Profile(name, bio, likes, revision)


def load_profile(server, user):
    with transaction() as db:
        return read_profile(db, server, user)


def save_profile(server, user, original, draft):
    with transaction() as db:
        if read_profile(db, server, user) != original:
            return False
        db.execute("""
            INSERT INTO perfiles VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(servidor, usuario) DO UPDATE SET
                nombre=excluded.nombre, bio=excluded.bio, revision=perfiles.revision+1
        """, (server, user, draft.name, draft.bio))
        db.execute("DELETE FROM gustos WHERE servidor=? AND usuario=?", (server, user))
        db.executemany(
            "INSERT INTO gustos (servidor, usuario, gusto, etiqueta) VALUES (?, ?, ?, ?)",
            [(server, user, key, label) for key, label in draft.likes.items()],
        )
        return True


def card(member, profile, preview=False):
    embed = discord.Embed(title=profile.name or member.display_name, color=0xE875A5)
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Bio", value=profile.bio or "Sin biografía", inline=False)
    labels = " · ".join(profile.likes.values())
    if len(labels) > 1000:
        labels = labels[:997] + "…"
    embed.add_field(name="Gustos", value=labels or "Sin gustos registrados", inline=False)
    if preview:
        embed.set_footer(text="Vista previa privada · Al guardar, el perfil será visible con !perfil.")
    return embed


class Editor(discord.ui.Modal, title="Mi perfil"):
    def __init__(self, member, original, draft):
        super().__init__(timeout=600)
        self.member = member
        self.original = original
        self.nickname = discord.ui.TextInput(
            label="Nombre o apodo", default=draft.name or member.display_name, max_length=64,
        )
        self.bio = discord.ui.TextInput(
            label="Bio", style=discord.TextStyle.paragraph, required=False,
            default=draft.bio, max_length=400, placeholder="Cuéntanos algo sobre ti",
        )
        self.likes = discord.ui.TextInput(
            label="Gustos separados por saltos de línea", style=discord.TextStyle.paragraph,
            default="\n".join(draft.likes.values()), required=False,
            placeholder="Helado\nFlores rojas\nVideojuegos",
        )
        for field in (self.nickname, self.bio, self.likes):
            self.add_item(field)

    async def on_submit(self, interaction):
        name = self.nickname.value.strip()
        labels = [" ".join(line.split()) for line in self.likes.value.splitlines() if line.strip()]
        if not name or any(len(item) > 80 for item in labels):
            return await interaction.response.send_message(
                "Escribe un nombre y usa hasta 80 caracteres por gusto. Vuelve a abrir el formulario.",
                ephemeral=True,
            )
        draft = Profile(name, self.bio.value.strip(), {normalize(item): item for item in labels})
        await interaction.response.send_message(
            embed=card(self.member, draft, preview=True),
            view=Preview(self.member, self.original, draft), ephemeral=True,
        )


class Preview(discord.ui.View):
    def __init__(self, member, original, draft):
        super().__init__(timeout=600)
        self.member = member
        self.original = original
        self.draft = draft

    @discord.ui.button(label="Modificar", style=discord.ButtonStyle.secondary)
    async def edit(self, interaction, button):
        await interaction.response.send_modal(Editor(self.member, self.original, self.draft))

    @discord.ui.button(label="Terminar perfil", style=discord.ButtonStyle.success)
    async def finish(self, interaction, button):
        await interaction.response.defer()
        try:
            saved = await asyncio.to_thread(
                save_profile, self.member.guild.id, self.member.id, self.original, self.draft
            )
        except sqlite3.Error:
            return await interaction.followup.send("No pude guardar el perfil. Vuelve a intentarlo.", ephemeral=True)
        self.stop()
        message = ("¡Perfil guardado! Usa `!perfil` para verlo." if saved else
                   "Tus datos cambiaron mientras editabas. Abre `!perfil` para cargar la versión actual.")
        await interaction.edit_original_response(content=message, embed=None, view=None)


class ProfileMenu(discord.ui.View):
    def __init__(self, member, profile):
        super().__init__(timeout=600)
        self.member = member
        self.profile = profile
        if not profile.revision:
            self.open_editor.label = "Rellenar perfil"

    @discord.ui.button(label="Editar perfil", style=discord.ButtonStyle.primary)
    async def open_editor(self, interaction, button):
        if interaction.user.id != self.member.id:
            return await interaction.response.send_message("Abre tu propio perfil con `!perfil`.", ephemeral=True)
        if len("\n".join(self.profile.likes.values())) > 4000:
            return await interaction.response.send_message("Tus gustos superan el límite del formulario de Discord.", ephemeral=True)
        await interaction.response.send_modal(Editor(self.member, self.profile, self.profile))


@commands.command()
@commands.guild_only()
async def perfil(ctx, usuario: discord.Member = None):
    """Crea, edita o consulta un perfil del servidor."""
    member = usuario or ctx.author
    own = member.id == ctx.author.id
    profile = await asyncio.to_thread(load_profile, ctx.guild.id, member.id)
    if not profile.revision:
        if not own:
            return await ctx.send("Esa persona todavía no ha creado su perfil.")
        return await ctx.send(
            "🌸 **Crea tu perfil**\nCompleta tu nombre o apodo, bio y gustos. "
            "Podrás revisar el borrador en privado antes de guardarlo.",
            view=ProfileMenu(member, profile),
        )
    embed = card(member, profile)
    row = await asyncio.to_thread(marriage, ctx.guild.id, member.id)
    status = f"💍 Matrimonio con <@{row[1]}> desde {row[2][:10]}" if row else "Sin matrimonio"
    embed.add_field(name="Estado sentimental", value=status, inline=False)
    if row and row[1] == ctx.bot.user.id:
        embed.add_field(name="Insignia", value="👑 Amor de Miku")
    await ctx.send(embed=embed, view=ProfileMenu(member, profile) if own else None)


AVATAR_COMMENTS = (
    "Buuuu, charrooo 🗣️",
    "Aquí está el wn más weko del server.",
    "Qué bien te ves hoy <3",
    "@here miren a {usuario}, se ve hermoso 💗",
    "¿Y esa carita, {usuario}? ¿Tenís polola o te hacís? 👀",
    "Se busca a {usuario} por robarse el corazón de Miku.",
    "La cámara frontal se abrió sola y salió esta joyita.",
    "Oye, {usuario}, deja algo de facha pa los demás po.",
    "Mamá, te juro que en persona se ve mejor 😭",
    "Miku venía a burlarse, pero se puso nerviosa. >_<",
    "¿Quién dejó entrar a semejante modelo al server?",
    "Ya, ¿quién le puso el filtro de mino a {usuario}?",
)


@commands.command()
@commands.guild_only()
async def avatar(ctx, usuario: discord.Member = None):
    """Muestra el avatar del servidor con un comentario de Miku."""
    member = usuario or ctx.author
    comment = random.choice(AVATAR_COMMENTS).format(usuario=member.mention)
    embed = discord.Embed().set_image(url=member.display_avatar.with_size(1024).url)
    await ctx.send(comment, embed=embed, allowed_mentions=discord.AllowedMentions.none())
