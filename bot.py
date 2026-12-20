import asyncio
import json
import os
from pathlib import Path
from typing import Optional

from aiohttp import web
import discord
from discord import app_commands
from discord.ext import tasks

# ================= КОНФИГ =================
TOKEN = os.getenv("DISCORD_TOKEN", "")
PORT = int(os.getenv("PORT", "10000"))
DATA_FILE = Path("ranked_data.json")

# Каналы
FIND_1V1_CHANNEL_ID = 1583995644710756422
LEADERBOARD_CHANNEL_ID = 1583979478726742046
WIN_CHANNEL_ID = 1583995766093914133

# Роли доступа
WIN_ALLOWED_ROLE_IDS = {
    1583998761003253920,
    # При необходимости добавь ID роли "1v1 респ":
    # 0,
}

SENIOR_STAFF_ROLE_IDS = {
    1547303825415602306,
    1563280561513173072,
    1549137837394366484,
}

# Ранги (Master удалён, Unranked -> Бронза)
# Внимание: у Silver и Platinum в конфиге сейчас одинаковый ID 1583966842546946079.
RANK_TIERS = [
    {"name": "Diamond",  "min_points": 2400, "role_id": 1583966904505073819},
    {"name": "Platinum", "min_points": 1800, "role_id": 1583966842546946079},
    {"name": "Gold",     "min_points": 1200, "role_id": 1583966787043856485},
    {"name": "Silver",   "min_points": 900,  "role_id": 1583966842546946079},
    {"name": "Бронза",   "min_points": 600,  "role_id": 1583966661562732594},
]

ALL_RANK_ROLE_IDS = {t["role_id"] for t in RANK_TIERS}
WIN_POINTS = 100
DUCK_PENALTY = 50


# ================= ХРАНИЛИЩЕ =================
def load_data() -> dict:
    if not DATA_FILE.exists():
        return {"users": {}, "leaderboard_message_id": None}
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        raw.setdefault("users", {})
        raw.setdefault("leaderboard_message_id", None)
        return raw
    except (json.JSONDecodeError, OSError):
        return {"users": {}, "leaderboard_message_id": None}


def save_data(data: dict) -> None:
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_user_record(data: dict, user_id: int) -> dict:
    key = str(user_id)
    if key not in data["users"]:
        data["users"][key] = {
            "points": 0,
            "wins": 0,
            "ducks": 0,
            "rank": "Бронза",
        }
    record = data["users"][key]
    if record.get("rank") in (None, "", "Unranked"):
        record["rank"] = "Бронза"
    return record


def resolve_rank(points: int) -> str:
    for tier in RANK_TIERS:
        if points >= tier["min_points"]:
            return tier["name"]
    return "Бронза"


# ================= ПРОВЕРКИ ПРАВ =================
def has_any_role(member: discord.Member, role_ids: set[int]) -> bool:
    if member.guild_permissions.administrator:
        return True
    return any(role.id in role_ids for role in member.roles)


def is_senior_staff(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and has_any_role(
        interaction.user, SENIOR_STAFF_ROLE_IDS
    )


def can_use_win(interaction: discord.Interaction) -> bool:
    if not isinstance(interaction.user, discord.Member):
        return False
    return has_any_role(interaction.user, WIN_ALLOWED_ROLE_IDS | SENIOR_STAFF_ROLE_IDS)


# ================= БОТ =================
intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)
state = load_data()


async def sync_member_rank_roles(guild: discord.Guild, member: discord.Member, rank_name: str) -> None:
    target_tier = next((t for t in RANK_TIERS if t["name"] == rank_name), None)
    target_role_id = target_tier["role_id"] if target_tier else None

    roles_to_remove = [
        r for r in member.roles
        if r.id in ALL_RANK_ROLE_IDS and r.id != target_role_id
    ]
    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove, reason="Ranked rank update")
        except discord.Forbidden:
            pass

    if target_role_id is not None:
        target_role = guild.get_role(target_role_id)
        if target_role and target_role not in member.roles:
            try:
                await member.add_roles(target_role, reason="Ranked rank update")
            except discord.Forbidden:
                pass


async def apply_points_and_sync(
    guild: Optional[discord.Guild],
    user_id: int,
    delta_points: int = 0,
    delta_wins: int = 0,
    delta_ducks: int = 0,
    forced_rank: Optional[str] = None,
) -> dict:
    rec = get_user_record(state, user_id)
    rec["points"] = max(0, int(rec["points"]) + delta_points)
    rec["wins"] = max(0, int(rec["wins"]) + delta_wins)
    rec["ducks"] = max(0, int(rec["ducks"]) + delta_ducks)

    new_rank = forced_rank if forced_rank else resolve_rank(rec["points"])
    rec["rank"] = new_rank
    save_data(state)

    if guild is not None:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                member = None
        if member is not None:
            await sync_member_rank_roles(guild, member, new_rank)

    return rec


def build_leaderboard_embed(guild: Optional[discord.Guild]) -> discord.Embed:
    users = state.get("users", {})
    sorted_users = sorted(
        users.items(),
        key=lambda item: (item[1].get("points", 0), item[1].get("wins", 0)),
        reverse=True,
    )[:15]

    lines = []
    for idx, (uid, info) in enumerate(sorted_users, start=1):
        member = guild.get_member(int(uid)) if guild else None
        name = member.display_name if member else f"<@{uid}>"
        pts = info.get("points", 0)
        wins = info.get("wins", 0)
        rank = info.get("rank", "Бронза")
        if rank == "Unranked":
            rank = "Бронза"
        lines.append(f"**{idx}.** {name} — **{pts} pts** | {rank} | Побед: {wins}")

    embed = discord.Embed(
        title="Рейтинговый лидерборд",
        description="\n".join(lines) if lines else "Пока нет записей в рейтинге.",
        color=discord.Color.dark_red(),
    )
    return embed


async def update_leaderboard_message() -> None:
    channel = bot.get_channel(LEADERBOARD_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        return

    embed = build_leaderboard_embed(channel.guild)
    msg_id = state.get("leaderboard_message_id")

    if msg_id:
        try:
            msg = await channel.fetch_message(int(msg_id))
            await msg.edit(embed=embed)
            return
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    msg = await channel.send(embed=embed)
    state["leaderboard_message_id"] = msg.id
    save_data(state)


@tasks.loop(minutes=2)
async def leaderboard_loop() -> None:
    await update_leaderboard_message()


@bot.event
async def on_ready() -> None:
    await tree.sync()
    if not leaderboard_loop.is_running():
        leaderboard_loop.start()
    await update_leaderboard_message()
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


# ================= КОМАНДЫ =================
@tree.command(name="find", description="Поиск соперника для матча 1v1")
async def cmd_find(interaction: discord.Interaction) -> None:
    if interaction.channel_id != FIND_1V1_CHANNEL_ID:
        await interaction.response.send_message(
            f"Использовать `/find` можно только в <#{FIND_1V1_CHANNEL_ID}>.",
            ephemeral=True,
        )
        return

    rec = get_user_record(state, interaction.user.id)
    embed = discord.Embed(
        title="Поиск 1v1",
        description=f"{interaction.user.mention} ищет соперника на матч 1v1.",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Ранг", value=rec["rank"], inline=True)
    embed.add_field(name="Очки", value=str(rec["points"]), inline=True)
    await interaction.response.send_message(embed=embed)


@tree.command(name="stats", description="Показать статистику игрока")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def cmd_stats(interaction: discord.Interaction, member: Optional[discord.Member] = None) -> None:
    target = member or interaction.user
    rec = get_user_record(state, target.id)
    embed = discord.Embed(title=f"Статистика — {target.display_name}", color=discord.Color.red())
    embed.add_field(name="Ранг", value=rec["rank"], inline=True)
    embed.add_field(name="Очки", value=str(rec["points"]), inline=True)
    embed.add_field(name="Победы", value=str(rec["wins"]), inline=True)
    embed.add_field(name="Штрафы (/duck)", value=str(rec["ducks"]), inline=True)
    await interaction.response.send_message(embed=embed)


@tree.command(name="win", description="Зафиксировать победу 1v1")
@app_commands.describe(winner="Победитель", loser="Проигравший", score="Счёт (например, 3:1)")
async def cmd_win(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
    score: Optional[str] = None,
) -> None:
    if not can_use_win(interaction):
        await interaction.response.send_message("Недостаточно прав для `/win`.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    rec = await apply_points_and_sync(
        interaction.guild,
        winner.id,
        delta_points=WIN_POINTS,
        delta_wins=1,
    )
    get_user_record(state, loser.id)
    save_data(state)

    win_channel = bot.get_channel(WIN_CHANNEL_ID)
    if isinstance(win_channel, discord.TextChannel):
        embed = discord.Embed(title="Результат матча 1v1", color=discord.Color.green())
        embed.add_field(name="Победитель", value=winner.mention, inline=True)
        embed.add_field(name="Проигравший", value=loser.mention, inline=True)
        if score:
            embed.add_field(name="Счёт", value=score, inline=True)
        embed.add_field(name="Награда", value=f"+{WIN_POINTS} pts (итого: {rec['points']}, ранг: {rec['rank']})", inline=False)
        await win_channel.send(embed=embed)

    await update_leaderboard_message()
    await interaction.followup.send(f"Победа {winner.mention} записана в <#{WIN_CHANNEL_ID}>.", ephemeral=True)


@tree.command(name="add_win", description="Начислить победу вручную (высший стафф)")
@app_commands.describe(member="Игрок", count="Количество побед", points="Очки за победу")
async def cmd_add_win(
    interaction: discord.Interaction,
    member: discord.Member,
    count: int = 1,
    points: int = WIN_POINTS,
) -> None:
    if not is_senior_staff(interaction):
        await interaction.response.send_message("Команда доступна только высшему стаффу.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    rec = await apply_points_and_sync(
        interaction.guild,
        member.id,
        delta_points=count * points,
        delta_wins=count,
    )
    await update_leaderboard_message()
    await interaction.followup.send(
        f"{member.mention}: +{count} побед, очков {rec['points']}, ранг {rec['rank']}.",
        ephemeral=True,
    )


@tree.command(name="set_rank", description="Выдать/задать ранг вручную (высший стафф)")
@app_commands.describe(member="Игрок", rank="Бронза, Silver, Gold, Platinum или Diamond")
async def cmd_set_rank(interaction: discord.Interaction, member: discord.Member, rank: str) -> None:
    if not is_senior_staff(interaction):
        await interaction.response.send_message("Команда доступна только высшему стаффу.", ephemeral=True)
        return

    tier = next((t for t in RANK_TIERS if t["name"].lower() == rank.lower()), None)
    if tier is None:
        await interaction.response.send_message(
            "Доступные ранги: Бронза, Silver, Gold, Platinum, Diamond.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    rec = get_user_record(state, member.id)
    target_points = max(rec["points"], tier["min_points"])
    await apply_points_and_sync(
        interaction.guild,
        member.id,
        delta_points=target_points - rec["points"],
        forced_rank=tier["name"],
    )
    await update_leaderboard_message()
    await interaction.followup.send(f"Ранг {tier['name']} выдан {member.mention}.", ephemeral=True)


@tree.command(name="duck", description="Выдать штраф по очкам (высший стафф)")
@app_commands.describe(member="Игрок", penalty="Штраф в очках (по умолчанию 50)", reason="Причина")
async def cmd_duck(
    interaction: discord.Interaction,
    member: discord.Member,
    penalty: int = DUCK_PENALTY,
    reason: Optional[str] = None,
) -> None:
    if not is_senior_staff(interaction):
        await interaction.response.send_message("Команда доступна только высшему стаффу.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    rec = await apply_points_and_sync(
        interaction.guild,
        member.id,
        delta_points=-abs(penalty),
        delta_ducks=1,
    )
    await update_leaderboard_message()
    msg = f"Штраф -{abs(penalty)} pts для {member.mention}. Очков: {rec['points']}, ранг: {rec['rank']}."
    if reason:
        msg += f" Причина: {reason}"
    await interaction.followup.send(msg, ephemeral=True)


# ================= HEALTHCHECK ДЛЯ RENDER =================
async def start_health_server() -> web.AppRunner:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Health server listening on 0.0.0.0:{PORT}")
    return runner


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("Не задана переменная окружения DISCORD_TOKEN.")

    runner = await start_health_server()
    try:
        async with bot:
            await bot.start(TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
