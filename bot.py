import json
import os
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

POINTS_PER_WIN = 100
LOSS_PENALTY = 0  # Поставь > 0, если за поражение нужно снимать очки (например, 50)

RANKS = [
    (0, "Unranked", 1583966904505073819),
    (500, "Silver", 1583966842546946079),
    (1500, "Platinum", 1583966787043856485),
    (3000, "Diamond", 1583966661562732594),
    (5000, "Master", 1583966505899393084),
]
STAFF_ROLE_ID = 0

FALLBACK_DUCKS = [
    "https://random-d.uk/api/v2/images/1.jpg",
    "https://random-d.uk/api/v2/images/2.jpg",
    "https://random-d.uk/api/v2/images/3.jpg",
]


def load_json(path: str, default: dict) -> dict:
    if not os.path.exists(path):
        return dict(default)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else dict(default)
    except (json.JSONDecodeError, OSError):
        return dict(default)


def save_json(path: str, data: dict) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_players() -> dict:
    return load_json(DATA_FILE, {})


def save_players(data: dict) -> None:
    save_json(DATA_FILE, data)


def load_lb_state() -> dict:
    return load_json(STATE_FILE, {"channel_id": None, "message_id": None})


def save_lb_state(channel_id: int | None, message_id: int | None) -> None:
    save_json(STATE_FILE, {"channel_id": channel_id, "message_id": message_id})


def get_rank_for_points(points: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if points >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


def get_rank_by_name(rank_name: str) -> tuple[int, str, int | None] | None:
    for thresh, name, role_id in RANKS:
        if name == rank_name:
            return thresh, name, role_id
    return None


def get_or_init_entry(data: dict, member: discord.Member) -> dict:
    key = str(member.id)
    entry = data.get(key, {})
    wins = int(entry.get("wins", 0))
    losses = int(entry.get("losses", 0))
    points = int(entry.get("points", wins * POINTS_PER_WIN))
    manual_rank = bool(entry.get("manual_rank", False))
    rank_name = entry.get("rank") or get_rank_for_points(points)[0]
    return {
        "wins": wins,
        "losses": losses,
        "points": points,
        "rank": rank_name,
        "name": member.display_name,
        "manual_rank": manual_rank,
    }


async def sync_discord_rank_roles(
    member: discord.Member, target_role_id: int | None
) -> None:
    managed_ids = {role_id for _, _, role_id in RANKS if role_id}
    if not managed_ids:
        return
    to_remove = [
        r for r in member.roles if r.id in managed_ids and r.id != target_role_id
    ]
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="Auto rank update")
        except discord.Forbidden:
            pass
    if target_role_id:
        role = member.guild.get_role(target_role_id)
        if role and role not in member.roles:
            try:
                await member.add_roles(role, reason="Auto rank update")
            except discord.Forbidden:
                pass


def build_leaderboard_embed(guild: discord.Guild | None, data: dict) -> discord.Embed:
    sorted_players = sorted(
        data.items(),
        key=lambda item: int(
            item[1].get("points", int(item[1].get("wins", 0)) * POINTS_PER_WIN)
        ),
        reverse=True,
    )[:15]

    embed = discord.Embed(
        title="Leaderboard — 1v1",
        color=discord.Color.dark_red(),
    )

    if not sorted_players:
        embed.description = "Пока нет записей."
        return embed

    lines = []
    for idx, (user_id, entry) in enumerate(sorted_players, start=1):
        wins = int(entry.get("wins", 0))
        losses = int(entry.get("losses", 0))
        points = int(entry.get("points", wins * POINTS_PER_WIN))
        rank_name = entry.get("rank") or get_rank_for_points(points)[0]
        manual_tag = " [manual]" if entry.get("manual_rank") else ""
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        lines.append(
            f"**{idx}.** {name} — **{points}** pts ({wins}W / {losses}L) · *{rank_name}*{manual_tag}"
        )

    embed.description = "\n".join(lines)
    return embed


async def refresh_leaderboard(
    force_channel: discord.abc.Messageable | None = None,
) -> tuple[bool, str]:
    state = load_lb_state()
    channel = force_channel

    if channel is None:
        channel_id = state.get("channel_id")
        if not channel_id:
            return False, "Канал лидерборда ещё не задан. Используй `/init_lb`."
        fetched = bot.get_channel(int(channel_id))
        if fetched is None:
            try:
                fetched = await bot.fetch_channel(int(channel_id))
            except Exception:
                return False, "Не удалось найти канал лидерборда."
        channel = fetched

    guild = getattr(channel, "guild", None)
    data = load_players()
    embed = build_leaderboard_embed(guild, data)

    old_message_id = state.get("message_id")
    if old_message_id and hasattr(channel, "fetch_message"):
        try:
            old_msg = await channel.fetch_message(int(old_message_id))
            await old_msg.delete()
        except Exception:
            pass

    new_msg = await channel.send(embed=embed)
    channel_id_val = getattr(channel, "id", None)
    save_lb_state(channel_id_val, new_msg.id)
    return True, f"Лидерборд обновлён в <#{channel_id_val}>."


class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_keep_alive() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


intents = discord.Intents.default()
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree


def is_staff(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    if STAFF_ROLE_ID:
        return any(r.id == STAFF_ROLE_ID for r in interaction.user.roles)
    return False


@tasks.loop(minutes=30)
async def leaderboard_loop():
    await refresh_leaderboard()


@leaderboard_loop.before_loop
async def before_leaderboard_loop():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    try:
        await tree.sync()
    except Exception as e:
        print(f"Sync error: {e}")

    if not leaderboard_loop.is_running():
        leaderboard_loop.start()

    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@tree.command(
    name="init_lb",
    description="Инициализировать и запустить автообновление лидерборда каждые 30 минут",
)
@app_commands.describe(channel="Канал для лидерборда (по умолчанию — текущий)")
async def init_lb(
    interaction: discord.Interaction, channel: discord.TextChannel | None = None
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    target_channel = channel or interaction.channel
    if target_channel is None:
        await interaction.response.send_message(
            "Не удалось определить канал.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    ok, msg = await refresh_leaderboard(force_channel=target_channel)
    if not leaderboard_loop.is_running():
        leaderboard_loop.start()
    await interaction.followup.send(msg, ephemeral=True)


@tree.command(name="stats", description="Показать очки, победы, поражения и ранг")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def stats(
    interaction: discord.Interaction, member: discord.Member | None = None
):
    target = member or interaction.user
    data = load_players()
    entry = get_or_init_entry(data, target)
    manual_note = " (ручной)" if entry["manual_rank"] else ""
    await interaction.response.send_message(
        f"**{target.display_name}** — **{entry['points']}** pts | "
        f"побед: **{entry['wins']}**, поражений: **{entry['losses']}** | "
        f"ранг: **{entry['rank']}**{manual_note}",
        ephemeral=True,
    )


@tree.command(
    name="win",
    description="Записать победу в 1v1: обновить очки, счёт W/L и ранги обоих",
)
@app_commands.describe(winner="Победитель", loser="Проигравший")
async def win(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    if winner.id == loser.id:
        await interaction.response.send_message(
            "Победитель и проигравший не могут быть одним человеком.",
            ephemeral=True,
        )
        return

    data = load_players()
    w_entry = get_or_init_entry(data, winner)
    l_entry = get_or_init_entry(data, loser)

    w_prev_points = w_entry["points"]
    l_prev_points = l_entry["points"]

    w_entry["wins"] += 1
    w_entry["points"] = w_prev_points + POINTS_PER_WIN
    w_delta = w_entry["points"] - w_prev_points

    l_entry["losses"] += 1
    l_entry["points"] = max(0, l_prev_points - LOSS_PENALTY)
    l_delta = l_entry["points"] - l_prev_points

    if w_entry["manual_rank"]:
        matched = get_rank_by_name(w_entry["rank"])
        w_role_id = matched[2] if matched else RANKS[0][2]
    else:
        w_rank, w_role_id = get_rank_for_points(w_entry["points"])
        w_entry["rank"] = w_rank

    if l_entry["manual_rank"]:
        matched = get_rank_by_name(l_entry["rank"])
        l_role_id = matched[2] if matched else RANKS[0][2]
    else:
        l_rank, l_role_id = get_rank_for_points(l_entry["points"])
        l_entry["rank"] = l_rank

    data[str(winner.id)] = w_entry
    data[str(loser.id)] = l_entry
    save_players(data)

    await sync_discord_rank_roles(winner, w_role_id)
    await sync_discord_rank_roles(loser, l_role_id)

    embed = discord.Embed(
        title="1v1 Match Recorded",
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name=f"🏆 Победитель: {winner.display_name}",
        value=(
            f"Ранг: **{w_entry['rank']}** (+{w_delta} pts → **{w_entry['points']}** pts)\n"
            f"Побед: **{w_entry['wins']}** | Поражений: **{w_entry['losses']}**"
        ),
        inline=False,
    )
    embed.add_field(
        name=f"💀 Проигравший: {loser.display_name}",
        value=(
            f"Ранг: **{l_entry['rank']}** ({l_delta} pts → **{l_entry['points']}** pts)\n"
            f"Побед: **{l_entry['wins']}** | Поражений: **{l_entry['losses']}**"
        ),
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@tree.command(
    name="add_win",
    description="Добавить победы (+100 очков за победу) и пересчитать ранг",
)
@app_commands.describe(
    member="Игрок", amount="Сколько побед добавить (можно отрицательное)"
)
async def add_win(
    interaction: discord.Interaction, member: discord.Member, amount: int = 1
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    data = load_players()
    entry = get_or_init_entry(data, member)
    new_wins = max(0, entry["wins"] + amount)
    delta_wins = new_wins - entry["wins"]
    new_points = max(0, entry["points"] + delta_wins * POINTS_PER_WIN)

    entry["wins"] = new_wins
    entry["points"] = new_points

    if entry["manual_rank"]:
        matched = get_rank_by_name(entry["rank"])
        role_id = matched[2] if matched else RANKS[0][2]
    else:
        rank_name, role_id = get_rank_for_points(new_points)
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"**{member.display_name}**: **{new_points}** pts | побед: **{new_wins}**, "
        f"поражений: **{entry['losses']}**, ранг: **{entry['rank']}**."
    )


@tree.command(
    name="set_rank",
    description="Вручную задать ранг (с откатом очков до порога и фиксацией)",
)
@app_commands.describe(member="Игрок", rank_name="Название ранга")
@app_commands.choices(
    rank_name=[app_commands.Choice(name=name, value=name) for _, name, _ in RANKS]
)
async def set_rank(
    interaction: discord.Interaction, member: discord.Member, rank_name: str
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    matched = get_rank_by_name(rank_name)
    if not matched:
        await interaction.response.send_message("Ранг не найден.", ephemeral=True)
        return

    threshold, name, role_id = matched
    data = load_players()
    entry = get_or_init_entry(data, member)
    entry["points"] = threshold
    entry["rank"] = name
    entry["manual_rank"] = True

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Ранг **{name}** зафиксирован для **{member.display_name}** "
        f"(очков: **{entry['points']}**, побед: **{entry['wins']}**, поражений: **{entry['losses']}**)."
    )


@tree.command(
    name="clear_manual_rank",
    description="Снять ручную фиксацию ранга и вернуть автопересчёт по очкам",
)
@app_commands.describe(member="Игрок")
async def clear_manual_rank(interaction: discord.Interaction, member: discord.Member):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    data = load_players()
    entry = get_or_init_entry(data, member)
    rank_name, role_id = get_rank_for_points(entry["points"])
    entry["rank"] = rank_name
    entry["manual_rank"] = False

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Автопересчёт возвращён для **{member.display_name}** — ранг: **{rank_name}** ({entry['points']} pts)."
    )


@tree.command(name="duck", description="Прислать случайную утку")
async def duck(interaction: discord.Interaction):
    await interaction.response.defer()
    image_url = None
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get("https://random-d.uk/api/v2/random") as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    image_url = payload.get("url")
    except Exception:
        image_url = None

    if not image_url:
        image_url = random.choice(FALLBACK_DUCKS)

    embed = discord.Embed(title="🦆 Random Duck", color=discord.Color.gold())
    embed.set_image(url=image_url)
    await interaction.followup.send(embed=embed)


def main():
    token = os.getenv("DISCORD_TOKEN") or os.getenv("TOKEN")
    if not token:
        raise RuntimeError(
            "Не задана переменная окружения DISCORD_TOKEN (или TOKEN)."
        )
    start_keep_alive()
    bot.run(token)


if __name__ == "__main__":
    main()
import json
import os
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

POINTS_PER_WIN = 100
LOSS_PENALTY = 0  # Поставь > 0, если за поражение нужно снимать очки (например, 50)

RANKS = [
    (0, "Unranked", 1583966904505073819),
    (500, "Silver", 1583966842546946079),
    (1500, "Platinum", 1583966787043856485),
    (3000, "Diamond", 1583966661562732594),
    (5000, "Master", 1583966505899393084),
]
STAFF_ROLE_ID = 0

FALLBACK_DUCKS = [
    "https://random-d.uk/api/v2/images/1.jpg",
    "https://random-d.uk/api/v2/images/2.jpg",
    "https://random-d.uk/api/v2/images/3.jpg",
]


def load_json(path: str, default: dict) -> dict:
    if not os.path.exists(path):
        return dict(default)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else dict(default)
    except (json.JSONDecodeError, OSError):
        return dict(default)


def save_json(path: str, data: dict) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def load_players() -> dict:
    return load_json(DATA_FILE, {})


def save_players(data: dict) -> None:
    save_json(DATA_FILE, data)


def load_lb_state() -> dict:
    return load_json(STATE_FILE, {"channel_id": None, "message_id": None})


def save_lb_state(channel_id: int | None, message_id: int | None) -> None:
    save_json(STATE_FILE, {"channel_id": channel_id, "message_id": message_id})


def get_rank_for_points(points: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if points >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


def get_rank_by_name(rank_name: str) -> tuple[int, str, int | None] | None:
    for thresh, name, role_id in RANKS:
        if name == rank_name:
            return thresh, name, role_id
    return None


def get_or_init_entry(data: dict, member: discord.Member) -> dict:
    key = str(member.id)
    entry = data.get(key, {})
    wins = int(entry.get("wins", 0))
    losses = int(entry.get("losses", 0))
    points = int(entry.get("points", wins * POINTS_PER_WIN))
    manual_rank = bool(entry.get("manual_rank", False))
    rank_name = entry.get("rank") or get_rank_for_points(points)[0]
    return {
        "wins": wins,
        "losses": losses,
        "points": points,
        "rank": rank_name,
        "name": member.display_name,
        "manual_rank": manual_rank,
    }


async def sync_discord_rank_roles(
    member: discord.Member, target_role_id: int | None
) -> None:
    managed_ids = {role_id for _, _, role_id in RANKS if role_id}
    if not managed_ids:
        return
    to_remove = [
        r for r in member.roles if r.id in managed_ids and r.id != target_role_id
    ]
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="Auto rank update")
        except discord.Forbidden:
            pass
    if target_role_id:
        role = member.guild.get_role(target_role_id)
        if role and role not in member.roles:
            try:
                await member.add_roles(role, reason="Auto rank update")
            except discord.Forbidden:
                pass


def build_leaderboard_embed(guild: discord.Guild | None, data: dict) -> discord.Embed:
    sorted_players = sorted(
        data.items(),
        key=lambda item: int(
            item[1].get("points", int(item[1].get("wins", 0)) * POINTS_PER_WIN)
        ),
        reverse=True,
    )[:15]

    embed = discord.Embed(
        title="Leaderboard — 1v1",
        color=discord.Color.dark_red(),
    )

    if not sorted_players:
        embed.description = "Пока нет записей."
        return embed

    lines = []
    for idx, (user_id, entry) in enumerate(sorted_players, start=1):
        wins = int(entry.get("wins", 0))
        losses = int(entry.get("losses", 0))
        points = int(entry.get("points", wins * POINTS_PER_WIN))
        rank_name = entry.get("rank") or get_rank_for_points(points)[0]
        manual_tag = " [manual]" if entry.get("manual_rank") else ""
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        lines.append(
            f"**{idx}.** {name} — **{points}** pts ({wins}W / {losses}L) · *{rank_name}*{manual_tag}"
        )

    embed.description = "\n".join(lines)
    return embed


async def refresh_leaderboard(
    force_channel: discord.abc.Messageable | None = None,
) -> tuple[bool, str]:
    state = load_lb_state()
    channel = force_channel

    if channel is None:
        channel_id = state.get("channel_id")
        if not channel_id:
            return False, "Канал лидерборда ещё не задан. Используй `/init_lb`."
        fetched = bot.get_channel(int(channel_id))
        if fetched is None:
            try:
                fetched = await bot.fetch_channel(int(channel_id))
            except Exception:
                return False, "Не удалось найти канал лидерборда."
        channel = fetched

    guild = getattr(channel, "guild", None)
    data = load_players()
    embed = build_leaderboard_embed(guild, data)

    old_message_id = state.get("message_id")
    if old_message_id and hasattr(channel, "fetch_message"):
        try:
            old_msg = await channel.fetch_message(int(old_message_id))
            await old_msg.delete()
        except Exception:
            pass

    new_msg = await channel.send(embed=embed)
    channel_id_val = getattr(channel, "id", None)
    save_lb_state(channel_id_val, new_msg.id)
    return True, f"Лидерборд обновлён в <#{channel_id_val}>."


class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_keep_alive() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


intents = discord.Intents.default()
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree


def is_staff(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    if STAFF_ROLE_ID:
        return any(r.id == STAFF_ROLE_ID for r in interaction.user.roles)
    return False


@tasks.loop(minutes=30)
async def leaderboard_loop():
    await refresh_leaderboard()


@leaderboard_loop.before_loop
async def before_leaderboard_loop():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    try:
        await tree.sync()
    except Exception as e:
        print(f"Sync error: {e}")

    if not leaderboard_loop.is_running():
        leaderboard_loop.start()

    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@tree.command(
    name="init_lb",
    description="Инициализировать и запустить автообновление лидерборда каждые 30 минут",
)
@app_commands.describe(channel="Канал для лидерборда (по умолчанию — текущий)")
async def init_lb(
    interaction: discord.Interaction, channel: discord.TextChannel | None = None
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    target_channel = channel or interaction.channel
    if target_channel is None:
        await interaction.response.send_message(
            "Не удалось определить канал.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)
    ok, msg = await refresh_leaderboard(force_channel=target_channel)
    if not leaderboard_loop.is_running():
        leaderboard_loop.start()
    await interaction.followup.send(msg, ephemeral=True)


@tree.command(name="stats", description="Показать очки, победы, поражения и ранг")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def stats(
    interaction: discord.Interaction, member: discord.Member | None = None
):
    target = member or interaction.user
    data = load_players()
    entry = get_or_init_entry(data, target)
    manual_note = " (ручной)" if entry["manual_rank"] else ""
    await interaction.response.send_message(
        f"**{target.display_name}** — **{entry['points']}** pts | "
        f"побед: **{entry['wins']}**, поражений: **{entry['losses']}** | "
        f"ранг: **{entry['rank']}**{manual_note}",
        ephemeral=True,
    )


@tree.command(
    name="win",
    description="Записать победу в 1v1: обновить очки, счёт W/L и ранги обоих",
)
@app_commands.describe(winner="Победитель", loser="Проигравший")
async def win(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    if winner.id == loser.id:
        await interaction.response.send_message(
            "Победитель и проигравший не могут быть одним человеком.",
            ephemeral=True,
        )
        return

    data = load_players()
    w_entry = get_or_init_entry(data, winner)
    l_entry = get_or_init_entry(data, loser)

    w_prev_points = w_entry["points"]
    l_prev_points = l_entry["points"]

    w_entry["wins"] += 1
    w_entry["points"] = w_prev_points + POINTS_PER_WIN
    w_delta = w_entry["points"] - w_prev_points

    l_entry["losses"] += 1
    l_entry["points"] = max(0, l_prev_points - LOSS_PENALTY)
    l_delta = l_entry["points"] - l_prev_points

    if w_entry["manual_rank"]:
        matched = get_rank_by_name(w_entry["rank"])
        w_role_id = matched[2] if matched else RANKS[0][2]
    else:
        w_rank, w_role_id = get_rank_for_points(w_entry["points"])
        w_entry["rank"] = w_rank

    if l_entry["manual_rank"]:
        matched = get_rank_by_name(l_entry["rank"])
        l_role_id = matched[2] if matched else RANKS[0][2]
    else:
        l_rank, l_role_id = get_rank_for_points(l_entry["points"])
        l_entry["rank"] = l_rank

    data[str(winner.id)] = w_entry
    data[str(loser.id)] = l_entry
    save_players(data)

    await sync_discord_rank_roles(winner, w_role_id)
    await sync_discord_rank_roles(loser, l_role_id)

    embed = discord.Embed(
        title="1v1 Match Recorded",
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name=f"🏆 Победитель: {winner.display_name}",
        value=(
            f"Ранг: **{w_entry['rank']}** (+{w_delta} pts → **{w_entry['points']}** pts)\n"
            f"Побед: **{w_entry['wins']}** | Поражений: **{w_entry['losses']}**"
        ),
        inline=False,
    )
    embed.add_field(
        name=f"💀 Проигравший: {loser.display_name}",
        value=(
            f"Ранг: **{l_entry['rank']}** ({l_delta} pts → **{l_entry['points']}** pts)\n"
            f"Побед: **{l_entry['wins']}** | Поражений: **{l_entry['losses']}**"
        ),
        inline=False,
    )
    await interaction.response.send_message(embed=embed)


@tree.command(
    name="add_win",
    description="Добавить победы (+100 очков за победу) и пересчитать ранг",
)
@app_commands.describe(
    member="Игрок", amount="Сколько побед добавить (можно отрицательное)"
)
async def add_win(
    interaction: discord.Interaction, member: discord.Member, amount: int = 1
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    data = load_players()
    entry = get_or_init_entry(data, member)
    new_wins = max(0, entry["wins"] + amount)
    delta_wins = new_wins - entry["wins"]
    new_points = max(0, entry["points"] + delta_wins * POINTS_PER_WIN)

    entry["wins"] = new_wins
    entry["points"] = new_points

    if entry["manual_rank"]:
        matched = get_rank_by_name(entry["rank"])
        role_id = matched[2] if matched else RANKS[0][2]
    else:
        rank_name, role_id = get_rank_for_points(new_points)
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"**{member.display_name}**: **{new_points}** pts | побед: **{new_wins}**, "
        f"поражений: **{entry['losses']}**, ранг: **{entry['rank']}**."
    )


@tree.command(
    name="set_rank",
    description="Вручную задать ранг (с откатом очков до порога и фиксацией)",
)
@app_commands.describe(member="Игрок", rank_name="Название ранга")
@app_commands.choices(
    rank_name=[app_commands.Choice(name=name, value=name) for _, name, _ in RANKS]
)
async def set_rank(
    interaction: discord.Interaction, member: discord.Member, rank_name: str
):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    matched = get_rank_by_name(rank_name)
    if not matched:
        await interaction.response.send_message("Ранг не найден.", ephemeral=True)
        return

    threshold, name, role_id = matched
    data = load_players()
    entry = get_or_init_entry(data, member)
    entry["points"] = threshold
    entry["rank"] = name
    entry["manual_rank"] = True

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Ранг **{name}** зафиксирован для **{member.display_name}** "
        f"(очков: **{entry['points']}**, побед: **{entry['wins']}**, поражений: **{entry['losses']}**)."
    )


@tree.command(
    name="clear_manual_rank",
    description="Снять ручную фиксацию ранга и вернуть автопересчёт по очкам",
)
@app_commands.describe(member="Игрок")
async def clear_manual_rank(interaction: discord.Interaction, member: discord.Member):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    data = load_players()
    entry = get_or_init_entry(data, member)
    rank_name, role_id = get_rank_for_points(entry["points"])
    entry["rank"] = rank_name
    entry["manual_rank"] = False

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Автопересчёт возвращён для **{member.display_name}** — ранг: **{rank_name}** ({entry['points']} pts)."
    )


@tree.command(name="duck", description="Прислать случайную утку")
async def duck(interaction: discord.Interaction):
    await interaction.response.defer()
    image_url = None
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get("https://random-d.uk/api/v2/random") as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    image_url = payload.get("url")
    except Exception:
        image_url = None

    if not image_url:
        image_url = random.choice(FALLBACK_DUCKS)

    embed = discord.Embed(title="🦆 Random Duck", color=discord.Color.gold())
    embed.set_image(url=image_url)
    await interaction.followup.send(embed=embed)


def main():
    token = os.getenv("DISCORD_TOKEN") or os.getenv("TOKEN")
    if not token:
        raise RuntimeError(
            "Не задана переменная окружения DISCORD_TOKEN (или TOKEN)."
        )
    start_keep_alive()
    bot.run(token)


if __name__ == "__main__":
    main()
