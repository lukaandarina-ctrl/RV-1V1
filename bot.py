import asyncio
import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

POINTS_PER_WIN = 100
LOSS_PENALTY = 100
DEFAULT_FIND_RANGE = 300

FIND_1V1_CHANNEL_ID = 1583995644710756422
LEADERBOARD_CHANNEL_ID = 1583979478726742046
WIN_CHANNEL_ID = 1583995766093914133

RANKS = [
    (0, "Бронза", 1583966661562732594),
    (500, "Silver", 1583966842546946079),
    (1500, "Platinum", 1583966787043856485),
    (3000, "Diamond", 1583966904505073819),
]
STAFF_ROLE_ID = 0
WIN_ALLOWED_ROLE_IDS = {1583998761003253920}
SENIOR_STAFF_ROLE_IDS = {
    1547303825415602306,
    1563280561513173072,
    1549137837394366484,
}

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


def normalize_rank_name(rank_name: str | None, points: int) -> str:
    if not rank_name or rank_name in ("Unranked", "Master"):
        return get_rank_for_points(points)[0]
    if get_rank_by_name(rank_name) is None:
        return get_rank_for_points(points)[0]
    return rank_name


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
    rank_name = normalize_rank_name(entry.get("rank"), points)
    return {
        "wins": wins,
        "losses": losses,
        "points": points,
        "rank": rank_name,
        "name": member.display_name,
        "manual_rank": manual_rank,
        "last_seen": int(entry.get("last_seen", time.time())),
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
        rank_name = normalize_rank_name(entry.get("rank"), points)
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


async def delete_previous_leaderboards(
    channel: discord.abc.Messageable, saved_message_id: int | str | None
) -> None:
    deleted_ids: set[int] = set()

    if saved_message_id and hasattr(channel, "fetch_message"):
        try:
            msg_id = int(saved_message_id)
            old_msg = await channel.fetch_message(msg_id)
            await old_msg.delete()
            deleted_ids.add(msg_id)
        except Exception:
            pass

    if bot.user and hasattr(channel, "history"):
        try:
            async for msg in channel.history(limit=25):
                if msg.id in deleted_ids:
                    continue
                if msg.author.id == bot.user.id and msg.embeds:
                    title = msg.embeds[0].title or ""
                    if "Leaderboard" in title:
                        try:
                            await msg.delete()
                            deleted_ids.add(msg.id)
                        except Exception:
                            pass
        except Exception:
            pass


async def refresh_leaderboard(
    force_channel: discord.abc.Messageable | None = None,
) -> tuple[bool, str]:
    state = load_lb_state()
    channel = force_channel

    if channel is None:
        channel_id = state.get("channel_id") or LEADERBOARD_CHANNEL_ID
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

    await delete_previous_leaderboards(channel, state.get("message_id"))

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
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree


def is_staff(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    role_ids = {r.id for r in interaction.user.roles}
    if STAFF_ROLE_ID and STAFF_ROLE_ID in role_ids:
        return True
    return bool(role_ids & SENIOR_STAFF_ROLE_IDS)


def can_use_win(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    if is_staff(interaction):
        return True
    return any(r.id in WIN_ALLOWED_ROLE_IDS for r in interaction.user.roles)


def format_delta(delta: int) -> str:
    return f"+{delta}" if delta >= 0 else str(delta)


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
    name="find",
    description="Найти соперников с близким количеством очков для 1v1",
)
@app_commands.describe(
    range_pts="Допуск по очкам (по умолчанию 300)",
    count="Сколько кандидатов показать (1–5)",
)
async def find(
    interaction: discord.Interaction,
    range_pts: int = DEFAULT_FIND_RANGE,
    count: int = 3,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Команда доступна только на сервере.", ephemeral=True
        )
        return

    # Если команда вызвана в своей форумной ветке, пробуем зайти в тред при необходимости.
    if isinstance(interaction.channel, discord.Thread):
        if interaction.channel.archived and not interaction.channel.locked:
            try:
                await interaction.channel.edit(archived=False)
            except Exception:
                pass
        try:
            await interaction.channel.join()
        except Exception:
            pass

    range_pts = max(0, min(range_pts, 5000))
    count = max(1, min(count, 5))

    data = load_players()
    caller_key = str(interaction.user.id)
    caller_entry = get_or_init_entry(data, interaction.user)
    caller_entry["last_seen"] = int(time.time())
    data[caller_key] = caller_entry
    save_players(data)

    caller_points = caller_entry["points"]
    candidates = []

    for user_id, entry in data.items():
        if user_id == caller_key or not user_id.isdigit():
            continue
        member = interaction.guild.get_member(int(user_id))
        if member is None or member.bot:
            continue
        pts = int(entry.get("points", int(entry.get("wins", 0)) * POINTS_PER_WIN))
        diff = abs(pts - caller_points)
        rank_name = normalize_rank_name(entry.get("rank"), pts)
        candidates.append((diff, pts, member, rank_name))

    if not candidates:
        await interaction.response.send_message(
            f"Пока нет других игроков в базе для подбора (твои очки: **{caller_points}** pts).",
            ephemeral=True,
        )
        return

    in_range = [c for c in candidates if c[0] <= range_pts]
    pool = in_range if in_range else candidates
    pool.sort(key=lambda item: (item[0], -item[1]))
    selected = pool[:count]

    header_note = (
        f"в диапазоне **±{range_pts}** pts"
        if in_range
        else "в диапазоне никого нет — показаны ближайшие по рейтингу"
    )

    lines = []
    for i, (diff, pts, member, rank_name) in enumerate(selected, start=1):
        diff_label = "равный счёт" if diff == 0 else f"Δ {diff} pts"
        lines.append(
            f"**{i}.** {member.mention} — **{pts}** pts · *{rank_name}* ({diff_label})"
        )

    embed = discord.Embed(
        title="🎯 1v1 Matchmaking",
        description=(
            f"Твой рейтинг: **{caller_points}** pts (*{caller_entry['rank']}*) — {header_note}\n\n"
            + "\n".join(lines)
        ),
        color=discord.Color.dark_red(),
    )
    await interaction.response.send_message(embed=embed)


@tree.command(
    name="win",
    description="Записать победу в 1v1: обновить очки, счёт W/L, стенды и ранги обоих",
)
@app_commands.describe(
    winner="Победитель",
    loser="Проигравший",
    score="Счёт (например, 3:0)",
    stands="Стенды, на которых шёл бой",
)
async def win(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
    score: str,
    stands: str,
):
    if not can_use_win(interaction):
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
    w_entry["last_seen"] = int(time.time())

    l_entry["losses"] += 1
    l_entry["points"] = max(0, l_prev_points - LOSS_PENALTY)
    l_delta = l_entry["points"] - l_prev_points
    l_entry["last_seen"] = int(time.time())

    if w_entry["manual_rank"]:
        w_rank = normalize_rank_name(w_entry["rank"], w_entry["points"])
        w_entry["rank"] = w_rank
        matched = get_rank_by_name(w_rank)
        w_role_id = matched[2] if matched else RANKS[0][2]
    else:
        w_rank, w_role_id = get_rank_for_points(w_entry["points"])
        w_entry["rank"] = w_rank

    if l_entry["manual_rank"]:
        l_rank = normalize_rank_name(l_entry["rank"], l_entry["points"])
        l_entry["rank"] = l_rank
        matched = get_rank_by_name(l_rank)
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
        title="⚔️ 1v1 Match Result",
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name=f"Match: {winner.display_name} vs {loser.display_name}",
        value=(
            f"**{winner.display_name}** won **{score}** · Stands: **{stands}**\n\n"
            f"🏆 Победитель: **{winner.display_name}** (*{w_entry['rank']}*)\n"
            f"└ Очки: **{w_prev_points}** → **{w_entry['points']}** pts (**{format_delta(w_delta)}**)\n\n"
            f"💀 Проигравший: **{loser.display_name}** (*{l_entry['rank']}*)\n"
            f"└ Очки: **{l_prev_points}** → **{l_entry['points']}** pts (**{format_delta(l_delta)}**)"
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
    prev_points = entry["points"]
    new_wins = max(0, entry["wins"] + amount)
    delta_wins = new_wins - entry["wins"]
    new_points = max(0, entry["points"] + delta_wins * POINTS_PER_WIN)

    entry["wins"] = new_wins
    entry["points"] = new_points
    entry["last_seen"] = int(time.time())

    if entry["manual_rank"]:
        rank_name = normalize_rank_name(entry["rank"], new_points)
        entry["rank"] = rank_name
        matched = get_rank_by_name(rank_name)
        role_id = matched[2] if matched else RANKS[0][2]
    else:
        rank_name, role_id = get_rank_for_points(new_points)
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    delta_pts = new_points - prev_points
    await interaction.response.send_message(
        f"**{member.display_name}**: **{prev_points}** → **{new_points}** pts "
        f"(**{format_delta(delta_pts)}**) | побед: **{new_wins}**, "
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
    entry["last_seen"] = int(time.time())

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
    entry["last_seen"] = int(time.time())

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Автопересчёт возвращён для **{member.display_name}** — ранг: **{rank_name}** ({entry['points']} pts)."
    )


@tree.command(name="duck", description="Прислать случайную утку и залогировать в 1v1 результаты")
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

    log_channel = bot.get_channel(WIN_CHANNEL_ID)
    if log_channel is None:
        try:
            log_channel = await bot.fetch_channel(WIN_CHANNEL_ID)
        except Exception:
            log_channel = None

    if log_channel is not None and hasattr(log_channel, "send"):
        log_embed = discord.Embed(
            title="🦆 /duck Log",
            description=f"Пользователь: {interaction.user.mention} (`{interaction.user.id}`)",
            color=discord.Color.gold(),
        )
        log_embed.set_image(url=image_url)
        try:
            await log_channel.send(embed=log_embed)
        except Exception:
            pass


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
import asyncio
import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

POINTS_PER_WIN = 100
LOSS_PENALTY = 100
DEFAULT_FIND_RANGE = 300

FIND_1V1_CHANNEL_ID = 1583995644710756422
LEADERBOARD_CHANNEL_ID = 1583979478726742046
WIN_CHANNEL_ID = 1583995766093914133

RANKS = [
    (0, "Бронза", 1583966661562732594),
    (500, "Silver", 1583966842546946079),
    (1500, "Platinum", 1583966787043856485),
    (3000, "Diamond", 1583966904505073819),
]
STAFF_ROLE_ID = 0
WIN_ALLOWED_ROLE_IDS = {1583998761003253920}
SENIOR_STAFF_ROLE_IDS = {
    1547303825415602306,
    1563280561513173072,
    1549137837394366484,
}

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


def normalize_rank_name(rank_name: str | None, points: int) -> str:
    if not rank_name or rank_name in ("Unranked", "Master"):
        return get_rank_for_points(points)[0]
    if get_rank_by_name(rank_name) is None:
        return get_rank_for_points(points)[0]
    return rank_name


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
    rank_name = normalize_rank_name(entry.get("rank"), points)
    return {
        "wins": wins,
        "losses": losses,
        "points": points,
        "rank": rank_name,
        "name": member.display_name,
        "manual_rank": manual_rank,
        "last_seen": int(entry.get("last_seen", time.time())),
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
        rank_name = normalize_rank_name(entry.get("rank"), points)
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


async def delete_previous_leaderboards(
    channel: discord.abc.Messageable, saved_message_id: int | str | None
) -> None:
    deleted_ids: set[int] = set()

    if saved_message_id and hasattr(channel, "fetch_message"):
        try:
            msg_id = int(saved_message_id)
            old_msg = await channel.fetch_message(msg_id)
            await old_msg.delete()
            deleted_ids.add(msg_id)
        except Exception:
            pass

    if bot.user and hasattr(channel, "history"):
        try:
            async for msg in channel.history(limit=25):
                if msg.id in deleted_ids:
                    continue
                if msg.author.id == bot.user.id and msg.embeds:
                    title = msg.embeds[0].title or ""
                    if "Leaderboard" in title:
                        try:
                            await msg.delete()
                            deleted_ids.add(msg.id)
                        except Exception:
                            pass
        except Exception:
            pass


async def refresh_leaderboard(
    force_channel: discord.abc.Messageable | None = None,
) -> tuple[bool, str]:
    state = load_lb_state()
    channel = force_channel

    if channel is None:
        channel_id = state.get("channel_id") or LEADERBOARD_CHANNEL_ID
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

    await delete_previous_leaderboards(channel, state.get("message_id"))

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
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree


def is_staff(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    perms = interaction.user.guild_permissions
    if perms.administrator or perms.manage_guild:
        return True
    role_ids = {r.id for r in interaction.user.roles}
    if STAFF_ROLE_ID and STAFF_ROLE_ID in role_ids:
        return True
    return bool(role_ids & SENIOR_STAFF_ROLE_IDS)


def can_use_win(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return False
    if is_staff(interaction):
        return True
    return any(r.id in WIN_ALLOWED_ROLE_IDS for r in interaction.user.roles)


def format_delta(delta: int) -> str:
    return f"+{delta}" if delta >= 0 else str(delta)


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
    name="find",
    description="Найти соперников с близким количеством очков для 1v1",
)
@app_commands.describe(
    range_pts="Допуск по очкам (по умолчанию 300)",
    count="Сколько кандидатов показать (1–5)",
)
async def find(
    interaction: discord.Interaction,
    range_pts: int = DEFAULT_FIND_RANGE,
    count: int = 3,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message(
            "Команда доступна только на сервере.", ephemeral=True
        )
        return

    # Если команда вызвана в своей форумной ветке, пробуем зайти в тред при необходимости.
    if isinstance(interaction.channel, discord.Thread):
        if interaction.channel.archived and not interaction.channel.locked:
            try:
                await interaction.channel.edit(archived=False)
            except Exception:
                pass
        try:
            await interaction.channel.join()
        except Exception:
            pass

    range_pts = max(0, min(range_pts, 5000))
    count = max(1, min(count, 5))

    data = load_players()
    caller_key = str(interaction.user.id)
    caller_entry = get_or_init_entry(data, interaction.user)
    caller_entry["last_seen"] = int(time.time())
    data[caller_key] = caller_entry
    save_players(data)

    caller_points = caller_entry["points"]
    candidates = []

    for user_id, entry in data.items():
        if user_id == caller_key or not user_id.isdigit():
            continue
        member = interaction.guild.get_member(int(user_id))
        if member is None or member.bot:
            continue
        pts = int(entry.get("points", int(entry.get("wins", 0)) * POINTS_PER_WIN))
        diff = abs(pts - caller_points)
        rank_name = normalize_rank_name(entry.get("rank"), pts)
        candidates.append((diff, pts, member, rank_name))

    if not candidates:
        await interaction.response.send_message(
            f"Пока нет других игроков в базе для подбора (твои очки: **{caller_points}** pts).",
            ephemeral=True,
        )
        return

    in_range = [c for c in candidates if c[0] <= range_pts]
    pool = in_range if in_range else candidates
    pool.sort(key=lambda item: (item[0], -item[1]))
    selected = pool[:count]

    header_note = (
        f"в диапазоне **±{range_pts}** pts"
        if in_range
        else "в диапазоне никого нет — показаны ближайшие по рейтингу"
    )

    lines = []
    for i, (diff, pts, member, rank_name) in enumerate(selected, start=1):
        diff_label = "равный счёт" if diff == 0 else f"Δ {diff} pts"
        lines.append(
            f"**{i}.** {member.mention} — **{pts}** pts · *{rank_name}* ({diff_label})"
        )

    embed = discord.Embed(
        title="🎯 1v1 Matchmaking",
        description=(
            f"Твой рейтинг: **{caller_points}** pts (*{caller_entry['rank']}*) — {header_note}\n\n"
            + "\n".join(lines)
        ),
        color=discord.Color.dark_red(),
    )
    await interaction.response.send_message(embed=embed)


@tree.command(
    name="win",
    description="Записать победу в 1v1: обновить очки, счёт W/L, стенды и ранги обоих",
)
@app_commands.describe(
    winner="Победитель",
    loser="Проигравший",
    score="Счёт (например, 3:0)",
    stands="Стенды, на которых шёл бой",
)
async def win(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
    score: str,
    stands: str,
):
    if not can_use_win(interaction):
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
    w_entry["last_seen"] = int(time.time())

    l_entry["losses"] += 1
    l_entry["points"] = max(0, l_prev_points - LOSS_PENALTY)
    l_delta = l_entry["points"] - l_prev_points
    l_entry["last_seen"] = int(time.time())

    if w_entry["manual_rank"]:
        w_rank = normalize_rank_name(w_entry["rank"], w_entry["points"])
        w_entry["rank"] = w_rank
        matched = get_rank_by_name(w_rank)
        w_role_id = matched[2] if matched else RANKS[0][2]
    else:
        w_rank, w_role_id = get_rank_for_points(w_entry["points"])
        w_entry["rank"] = w_rank

    if l_entry["manual_rank"]:
        l_rank = normalize_rank_name(l_entry["rank"], l_entry["points"])
        l_entry["rank"] = l_rank
        matched = get_rank_by_name(l_rank)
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
        title="⚔️ 1v1 Match Result",
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name=f"Match: {winner.display_name} vs {loser.display_name}",
        value=(
            f"**{winner.display_name}** won **{score}** · Stands: **{stands}**\n\n"
            f"🏆 Победитель: **{winner.display_name}** (*{w_entry['rank']}*)\n"
            f"└ Очки: **{w_prev_points}** → **{w_entry['points']}** pts (**{format_delta(w_delta)}**)\n\n"
            f"💀 Проигравший: **{loser.display_name}** (*{l_entry['rank']}*)\n"
            f"└ Очки: **{l_prev_points}** → **{l_entry['points']}** pts (**{format_delta(l_delta)}**)"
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
    prev_points = entry["points"]
    new_wins = max(0, entry["wins"] + amount)
    delta_wins = new_wins - entry["wins"]
    new_points = max(0, entry["points"] + delta_wins * POINTS_PER_WIN)

    entry["wins"] = new_wins
    entry["points"] = new_points
    entry["last_seen"] = int(time.time())

    if entry["manual_rank"]:
        rank_name = normalize_rank_name(entry["rank"], new_points)
        entry["rank"] = rank_name
        matched = get_rank_by_name(rank_name)
        role_id = matched[2] if matched else RANKS[0][2]
    else:
        rank_name, role_id = get_rank_for_points(new_points)
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    delta_pts = new_points - prev_points
    await interaction.response.send_message(
        f"**{member.display_name}**: **{prev_points}** → **{new_points}** pts "
        f"(**{format_delta(delta_pts)}**) | побед: **{new_wins}**, "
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
    entry["last_seen"] = int(time.time())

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
    entry["last_seen"] = int(time.time())

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)

    await interaction.response.send_message(
        f"Автопересчёт возвращён для **{member.display_name}** — ранг: **{rank_name}** ({entry['points']} pts)."
    )


@tree.command(name="duck", description="Прислать случайную утку и залогировать в 1v1 результаты")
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

    log_channel = bot.get_channel(WIN_CHANNEL_ID)
    if log_channel is None:
        try:
            log_channel = await bot.fetch_channel(WIN_CHANNEL_ID)
        except Exception:
            log_channel = None

    if log_channel is not None and hasattr(log_channel, "send"):
        log_embed = discord.Embed(
            title="🦆 /duck Log",
            description=f"Пользователь: {interaction.user.mention} (`{interaction.user.id}`)",
            color=discord.Color.gold(),
        )
        log_embed.set_image(url=image_url)
        try:
            await log_channel.send(embed=log_embed)
        except Exception:
            pass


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
55t
