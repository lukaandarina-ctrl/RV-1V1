import os
import discord
from discord import app_commands

TOKEN = os.getenv("DISCORD_TOKEN", "ВСТАВЬ_ТОКЕН_БОТА")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))  # ID канала логов

RANK_ORDER = ["Unranked", "Silver", "Gold", "Platinum", "Diamond"]

RANK_ROLES = {
    "Unranked": 1583966904505073819,
    "Silver": 1583966842546946079,
    "Gold": 1583966787043856485,
    "Platinum": 1583966661562732594,
    "Diamond": 1583966505899393084,
}

intents = discord.Intents.default()
intents.members = True

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


async def send_log(guild: discord.Guild, text: str) -> None:
    if not LOG_CHANNEL_ID:
        return
    channel = guild.get_channel(LOG_CHANNEL_ID)
    if isinstance(channel, discord.TextChannel):
        await channel.send(text)


@client.event
async def on_ready() -> None:
    await tree.sync()
    print(f"Бот запущен как {client.user}")


@tree.command(name="setrank", description="Выдать ранг участнику и снять остальные ранги")
@app_commands.describe(member="Участник", rank="Новый ранг")
@app_commands.choices(rank=[app_commands.Choice(name=r, value=r) for r in RANK_ORDER])
async def setrank(
    interaction: discord.Interaction,
    member: discord.Member,
    rank: app_commands.Choice[str],
) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return

    target_name = rank.value
    target_role = interaction.guild.get_role(RANK_ROLES[target_name])
    if target_role is None:
        await interaction.response.send_message(f"Роль {target_name} не найдена на сервере.", ephemeral=True)
        return

    rank_role_ids = set(RANK_ROLES.values())
    roles_to_remove = [r for r in member.roles if r.id in rank_role_ids and r.id != target_role.id]

    try:
        if roles_to_remove:
            await member.remove_roles(*roles_to_remove, reason=f"Смена ранга на {target_name}")
        if target_role not in member.roles:
            await member.add_roles(target_role, reason=f"Выдан ранг {target_name}")
    except discord.Forbidden:
        await interaction.response.send_message(
            "Не хватает прав: поставь роль бота выше ролей рангов.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(f"{member.mention} теперь **{target_name}**.")
    await send_log(
        interaction.guild,
        f"[RANK] {interaction.user.mention} выдал **{target_name}** участнику {member.mention}.",
    )


@tree.command(name="rankup", description="Повысить ранг участника на 1 ступень")
@app_commands.describe(member="Участник")
async def rankup(interaction: discord.Interaction, member: discord.Member) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Команда работает только на сервере.", ephemeral=True)
        return

    current_index = -1
    for i, name in enumerate(RANK_ORDER):
        role = interaction.guild.get_role(RANK_ROLES[name])
        if role and role in member.roles:
            current_index = i

    if current_index == -1:
        next_name = "Unranked"
    elif current_index + 1 >= len(RANK_ORDER):
        await interaction.response.send_message(f"{member.mention} уже на максимальном ранге (**Diamond**).", ephemeral=True)
        return
    else:
        next_name = RANK_ORDER[current_index + 1]

    next_role = interaction.guild.get_role(RANK_ROLES[next_name])
    if next_role is None:
        await interaction.response.send_message(f"Роль {next_name} не найдена.", ephemeral=True)
        return

    rank_role_ids = set(RANK_ROLES.values())
    roles_to_remove = [r for r in member.roles if r.id in rank_role_ids and r.id != next_role.id]

    try:
        if roles_to_remove:
            await member.remove_roles(*roles_to_remove, reason=f"Rankup до {next_name}")
        await member.add_roles(next_role, reason=f"Rankup до {next_name}")
    except discord.Forbidden:
        await interaction.response.send_message(
            "Не хватает прав: поставь роль бота выше ролей рангов.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(f"{member.mention} повышен до **{next_name}**.")
    await send_log(
        interaction.guild,
        f"[RANKUP] {interaction.user.mention} повысил {member.mention} до **{next_name}**.",
    )


client.run(TOKEN)
