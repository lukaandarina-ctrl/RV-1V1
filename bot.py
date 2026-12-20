import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

POINTS_PER_WIN = 100
LOSS_PENALTY = 100
DUCK_PENALTY = 100
DEFAULT_FIND_RANGE = 300

FIND_1V1_CHANNEL_ID = 1583995644710756422
LEADERBOARD_CHANNEL_ID = 1583979478726742046
WIN_CHANNEL_ID = 1583995766093914133

TARGET_CHECK_ROLE_ID = 1547306227883835573
DIVIDER_1V1_ROLE_ID = 1583998626600853534
DUCK_ROLE_ID = 1560657876643745932
APEX_VIOLENT_ROLE_ID = 1560760503012163684

BRONZE_ROLE_ID = 1583966505899393084
RANKS = [
    (0, "Бронза", BRONZE_ROLE_ID),
    (500, "Silver", BRONZE_ROLE_ID),
    (1500, "Platinum", BRONZE_ROLE_ID),
    (3000, "Diamond", BRONZE_ROLE_ID),
]

STAFF_ROLE_ID = 0
WIN_ALLOWED_ROLE_IDS = {1583998761003253920}
SENIOR_STAFF_ROLE_IDS = {
    1547303825415602306,
    1563280561513173072,
    1549137837394366484,
}

FILE_LOCK = threading.Lock()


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
    with FILE_LOCK:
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


def get_entry_points(entry: dict) -> int:
    return int(entry.get("points", int(entry.get("wins", 0)) * POINTS_PER_WIN))


def get_rank_by_name(rank_name: str) -> tuple[int, str, int | None] | None:
    for thresh, name, role_id in RANKS:
        if name == rank_name:
            return thresh, name, role_id
    return None


def get_rank_for_points(points: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if points >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


def normalize_rank_name(rank_name: str | None, points: int) -> str:
    if not rank_name or rank_name in ("Unranked", "Master"):
        return get_rank_for_points(points)[0]
    if get_rank_by_name(rank_name) is None:
        return get_rank_for_points(points)[0]
    return rank_name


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


async def ensure_one_time_roles(
    member: discord.Member, role_ids: list[int], reason: str
) -> None:
    existing_ids = {r.id for r in member.roles}
    to_add: list[discord.Role] = []
    for role_id in role_ids:
        if not role_id or role_id in existing_ids:
            continue
        role = member.guild.get_role(role_id)
        if role is not None:
            to_add.append(role)
    if to_add:
        try:
            await member.add_roles(*to_add, reason=reason)
        except discord.Forbidden:
            pass


async def sync_discord_rank_roles(
    member: discord.Member,
    target_role_id: int | None,
    extra_one_time_role_ids: list[int] | None = None,
) -> None:
    managed_ids = {role_id for _, _, role_id in RANKS if role_id}
    if managed_ids:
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

    one_time_ids = [DIVIDER_1V1_ROLE_ID]
    if extra_one_time_role_ids:
        one_time_ids.extend(extra_one_time_role_ids)
    await ensure_one_time_roles(member, one_time_ids, reason="One-time divider sync")


def find_top_player_id(guild: discord.Guild, data: dict) -> int | None:
    best_user_id: int | None = None
    best_points = 0

    for user_id, entry in data.items():
        if not user_id.isdigit() or not isinstance(entry, dict):
            continue
        uid = int(user_id)
        member = guild.get_member(uid)
        if member is None or member.bot:
            continue
        pts = get_entry_points(entry)
        if pts <= 0:
            continue
        if best_user_id is None or pts > best_points:
            best_points = pts
            best_user_id = uid

    return best_user_id


async def sync_apex_role(guild: discord.Guild | None, data: dict) -> None:
    if guild is None or not APEX_VIOLENT_ROLE_ID:
        return
    apex_role = guild.get_role(APEX_VIOLENT_ROLE_ID)
    if apex_role is None:
        return

    leader_id = find_top_player_id(guild, data)

    for holder in list(apex_role.members):
        if holder.id != leader_id:
            try:
                await holder.remove_roles(apex_role, reason="No longer #1 on 1v1 leaderboard")
            except discord.Forbidden:
                pass

    if leader_id is not None:
        leader = guild.get_member(leader_id)
        if leader is not None and apex_role not in leader.roles:
            try:
                await leader.add_roles(apex_role, reason="Top 1 on 1v1 leaderboard")
            except discord.Forbidden:
                pass


def build_leaderboard_embed(guild: discord.Guild | None, data: dict) -> discord.Embed:
    sorted_players = sorted(
        data.items(),
        key=lambda item: get_entry_points(item[1] if isinstance(item[1], dict) else {}),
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
        points = get_entry_points(entry)
        rank_name = normalize_rank_name(entry.get("rank"), points)
        manual_tag = " [manual]" if entry.get("manual_rank") else ""
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        crown = " 👑" if idx == 1 and points > 0 else ""
        lines.append(
            f"**{idx}.** {name}{crown} — **{points}** pts ({wins}W / {losses}L) · *{rank_name}*{manual_tag}"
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
            async for msg in channel.history(limit=30):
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
    await sync_apex_role(guild, data)
    embed = build_leaderboard_embed(guild, data)

    await delete_previous_leaderboards(channel, state.get("message_id"))

    new_msg = await channel.send(embed=embed)
    channel_id_val = getattr(channel, "id", None)
    save_lb_state(channel_id_val, new_msg.id)
    return True, f"Лидерборд обновлён в <#{channel_id_val}>."


def schedule_leaderboard_refresh() -> None:
    try:
        asyncio.create_task(refresh_leaderboard())
    except RuntimeError:
        pass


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


async def send_match_log(embed: discord.Embed) -> None:
    log_channel = bot.get_channel(WIN_CHANNEL_ID)
    if log_channel is None:
        try:
            log_channel = await bot.fetch_channel(WIN_CHANNEL_ID)
        except Exception:
            return
    if log_channel is not None and hasattr(log_channel, "send"):
        try:
            await log_channel.send(embed=embed)
        except Exception:
            pass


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
    _, msg = await refresh_leaderboard(force_channel=target_channel)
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
        pts = get_entry_points(entry)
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
        w_role_id = matched[2] if matched else BRONZE_ROLE_ID
    else:
        w_rank, w_role_id = get_rank_for_points(w_entry["points"])
        w_entry["rank"] = w_rank

    if l_entry["manual_rank"]:
        l_rank = normalize_rank_name(l_entry["rank"], l_entry["points"])
        l_entry["rank"] = l_rank
        matched = get_rank_by_name(l_rank)
        l_role_id = matched[2] if matched else BRONZE_ROLE_ID
    else:
        l_rank, l_role_id = get_rank_for_points(l_entry["points"])
        l_entry["rank"] = l_rank

    data[str(winner.id)] = w_entry
    data[str(loser.id)] = l_entry
    save_players(data)

    await sync_discord_rank_roles(winner, w_role_id)
    await sync_discord_rank_roles(loser, l_role_id)
    await sync_apex_role(interaction.guild, data)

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
    if interaction.channel_id != WIN_CHANNEL_ID:
        await send_match_log(embed)
    schedule_leaderboard_refresh()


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
        role_id = matched[2] if matched else BRONZE_ROLE_ID
    else:
        rank_name, role_id = get_rank_for_points(new_points)
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(member, role_id)
    await sync_apex_role(interaction.guild, data)

    delta_pts = new_points - prev_points
    await interaction.response.send_message(
        f"**{member.display_name}**: **{prev_points}** → **{new_points}** pts "
        f"(**{format_delta(delta_pts)}**) | побед: **{new_wins}**, "
        f"поражений: **{entry['losses']}**, ранг: **{entry['rank']}**."
    )
    schedule_leaderboard_refresh()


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
    await sync_apex_role(interaction.guild, data)

    await interaction.response.send_message(
        f"Ранг **{name}** зафиксирован для **{member.display_name}** "
        f"(очков: **{entry['points']}**, побед: **{entry['wins']}**, поражений: **{entry['losses']}**)."
    )
    schedule_leaderboard_refresh()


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
    await sync_apex_role(interaction.guild, data)

    await interaction.response.send_message(
        f"Автопересчёт возвращён для **{member.display_name}** — ранг: **{rank_name}** ({entry['points']} pts)."
    )
    schedule_leaderboard_refresh()


@tree.command(
    name="duck",
    description="Записать техлуз/штраф 1v1 и залогировать в канал результатов",
)
@app_commands.describe(
    member="Игрок, которому выдаётся штраф",
    reason="Причина (например, не явился на 1v1)",
)
async def duck(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "Техлуз / штраф 1v1",
):
    if not can_use_win(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    data = load_players()
    entry = get_or_init_entry(data, member)
    prev_points = entry["points"]

    entry["losses"] += 1
    entry["points"] = max(0, prev_points - DUCK_PENALTY)
    delta = entry["points"] - prev_points
    entry["last_seen"] = int(time.time())

    if entry["manual_rank"]:
        rank_name = normalize_rank_name(entry["rank"], entry["points"])
        entry["rank"] = rank_name
        matched = get_rank_by_name(rank_name)
        role_id = matched[2] if matched else BRONZE_ROLE_ID
    else:
        rank_name, role_id = get_rank_for_points(entry["points"])
        entry["rank"] = rank_name

    data[str(member.id)] = entry
    save_players(data)
    await sync_discord_rank_roles(
        member,
        role_id,
        extra_one_time_role_ids=[DUCK_ROLE_ID] if DUCK_ROLE_ID else None,
    )
    await sync_apex_role(interaction.guild, data)

    embed = discord.Embed(
        title="⚔️ 1v1 Match Result",
        color=discord.Color.dark_red(),
    )
    embed.add_field(
        name=f"Penalty / Duck: {member.display_name}",
        value=(
            f"**{member.display_name}** получил штраф · Reason: **{reason}**\n\n"
            f"💀 Игрок: **{member.display_name}** (*{entry['rank']}*)\n"
            f"└ Очки: **{prev_points}** → **{entry['points']}** pts (**{format_delta(delta)}**)"
        ),
        inline=False,
    )
    await interaction.response.send_message(embed=embed)
    if interaction.channel_id != WIN_CHANNEL_ID:
        await send_match_log(embed)
    schedule_leaderboard_refresh()


@tree.command(
    name="reset",
    description="Сброс сезона: участникам с целевой ролью выдаёт Бронзу и разделитель 1v1",
)
async def reset_season(interaction: discord.Interaction):
    if not is_staff(interaction):
        await interaction.response.send_message("Недостаточно прав.", ephemeral=True)
        return

    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "Команда доступна только на сервере.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    target_role = guild.get_role(TARGET_CHECK_ROLE_ID)
    if target_role is None:
        await interaction.followup.send(
            f"Не найдена целевая роль `{TARGET_CHECK_ROLE_ID}`.", ephemeral=True
        )
        return

    data = load_players()
    now_ts = int(time.time())
    updated_count = 0

    for member in target_role.members:
        if member.bot:
            continue

        entry = get_or_init_entry(data, member)
        entry["wins"] = 0
        entry["losses"] = 0
        entry["points"] = 0
        entry["rank"] = RANKS[0][1]
        entry["manual_rank"] = False
        entry["last_seen"] = now_ts
        data[str(member.id)] = entry

        await sync_discord_rank_roles(member, BRONZE_ROLE_ID)
        updated_count += 1

    save_players(data)
    await sync_apex_role(guild, data)
    schedule_leaderboard_refresh()

    await interaction.followup.send(
        f"Сезон сброшен. Обработано участников с ролью <@&{TARGET_CHECK_ROLE_ID}>: **{updated_count}**.",
        ephemeral=True,
    )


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
