import os
import discord
from discord import app_commands
from discord.ext import tasks

LEADERBOARD_CHANNEL_ID = int(os.getenv("CHANNEL_ID", "1583979478726742046"))
LEADERBOARD_MESSAGE_ID = None


async def build_leaderboard_embed(bot: discord.Client) -> discord.Embed:
    embed = discord.Embed(title="Leaderboard", color=discord.Color.dark_red())
    rows = await get_leaderboard_rows()  # [(user_id, wins), ...]
    if not rows:
        embed.description = "Пока пусто."
        return embed

    lines = []
    for i, (user_id, wins) in enumerate(rows, start=1):
        lines.append(f"**{i}.** <@{user_id}> — **{wins}**")
    embed.description = "\n".join(lines)
    return embed


@tree.command(name="duck", description="Записать дук")
@app_commands.describe(winner_stand="Победивший стенд", gb_stand="ГБ стенд")
async def duck(interaction: discord.Interaction, winner_stand: str, gb_stand: str):
    await record_duck(interaction.user.id, winner_stand, gb_stand)
    embed = discord.Embed(
        title="Duck",
        description=f"Победитель: **{winner_stand}**\nГБ: **{gb_stand}**",
        color=discord.Color.dark_red(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=False)


@tree.command(name="init_lb", description="Опубликовать и запустить цикл лидерборда")
async def init_lb(interaction: discord.Interaction):
    global LEADERBOARD_MESSAGE_ID
    channel = bot.get_channel(LEADERBOARD_CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(LEADERBOARD_CHANNEL_ID)
    if not channel:
        await interaction.response.send_message("Канал не найден.", ephemeral=True)
        return

    embed = await build_leaderboard_embed(bot)
    new_msg = await channel.send(embed=embed)
    LEADERBOARD_MESSAGE_ID = new_msg.id

    if not leaderboard_loop.is_running():
        leaderboard_loop.start()

    await interaction.response.send_message("Лидерборд опубликован. Цикл обновления запущен.", ephemeral=True)


@tasks.loop(minutes=30)
async def leaderboard_loop():
    global LEADERBOARD_MESSAGE_ID
    channel = bot.get_channel(LEADERBOARD_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(LEADERBOARD_CHANNEL_ID)
        except discord.NotFound:
            return
    if not channel:
        return

    if LEADERBOARD_MESSAGE_ID is not None:
        try:
            old_msg = await channel.fetch_message(LEADERBOARD_MESSAGE_ID)
            await old_msg.delete()
        except discord.NotFound:
            pass

    embed = await build_leaderboard_embed(bot)
    new_msg = await channel.send(embed=embed)
    LEADERBOARD_MESSAGE_ID = new_msg.id
