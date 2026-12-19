import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

RANKS = [
    (0, "Recruit", None),
    (5, "Initiate", None),
    (15, "Vanguard", None),
    (30, "Enforcer", None),
    (50, "Warlord", None),
]
STAFF_ROLE_ID = 0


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


def get_rank_for_wins(wins: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if wins >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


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
        key=lambda item: int(item[1].get("wins", 0)),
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
        rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        lines.append(f"**{idx}.** {name} — **{wins}** wins · *{rank_name}*")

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
    description="Инициализировать и запустить автообновление лидерборда",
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


@tree.command(name="stats", description="Показать победы и ранг игрока")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def stats(
    interaction: discord.Interaction, member: discord.Member | None = None
):
    target = member or interaction.user
    data = load_players()
    entry = data.get(str(target.id), {"wins": 0, "rank": RANKS[0][1]})
    wins = int(entry.get("wins", 0))
    rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
    await interaction.response.send_message(
        f"**{target.display_name}** — побед: **{wins}**, ранг: **{rank_name}**",
        ephemeral=True,
    )


@tree.command(name="add_win", description="Добавить победы и пересчитать ранг")
@app_commands.describe(
    member="Игрок", amount="Сколько побед добавить (можно отрицательное)"
)
async def add_win(
    interaction: discord
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

RANKS = [
    (0, "Recruit", None),
    (5, "Initiate", None),
    (15, "Vanguard", None),
    (30, "Enforcer", None),
    (50, "Warlord", None),
]
STAFF_ROLE_ID = 0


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


def get_rank_for_wins(wins: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if wins >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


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
        key=lambda item: int(item[1].get("wins", 0)),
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
        rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        lines.append(f"**{idx}.** {name} — **{wins}** wins · *{rank_name}*")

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
    description="Инициализировать и запустить автообновление лидерборда",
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


@tree.command(name="stats", description="Показать победы и ранг игрока")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def stats(
    interaction: discord.Interaction, member: discord.Member | None = None
):
    target = member or interaction.user
    data = load_players()
    entry = data.get(str(target.id), {"wins": 0, "rank": RANKS[0][1]})
    wins = int(entry.get("wins", 0))
    rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
    await interaction.response.send_message(
        f"**{target.display_name}** — побед: **{wins}**, ранг: **{rank_name}**",
        ephemeral=True,
    )


@tree.command(name="add_win", description="Добавить победы и пересчитать ранг")
@app_commands.describe(
    member="Игрок", amount="Сколько побед добавить (можно отрицательное)"
)
async def add_win(
    interaction: discord
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks

DATA_FILE = "players.json"
STATE_FILE = "leaderboard_state.json"

RANKS = [
    (0, "Recruit", None),
    (5, "Initiate", None),
    (15, "Vanguard", None),
    (30, "Enforcer", None),
    (50, "Warlord", None),
]
STAFF_ROLE_ID = 0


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


def get_rank_for_wins(wins: int) -> tuple[str, int | None]:
    current_name = RANKS[0][1]
    current_role_id = RANKS[0][2]
    for threshold, name, role_id in RANKS:
        if wins >= threshold:
            current_name = name
            current_role_id = role_id
    return current_name, current_role_id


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
        key=lambda item: int(item[1].get("wins", 0)),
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
        rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
        member = (
            guild.get_member(int(user_id)) if guild and user_id.isdigit() else None
        )
        name = member.display_name if member else entry.get("name") or f"User {user_id}"
        lines.append(f"**{idx}.** {name} — **{wins}** wins · *{rank_name}*")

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
    description="Инициализировать и запустить автообновление лидерборда",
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


@tree.command(name="stats", description="Показать победы и ранг игрока")
@app_commands.describe(member="Игрок (по умолчанию — ты)")
async def stats(
    interaction: discord.Interaction, member: discord.Member | None = None
):
    target = member or interaction.user
    data = load_players()
    entry = data.get(str(target.id), {"wins": 0, "rank": RANKS[0][1]})
    wins = int(entry.get("wins", 0))
    rank_name = entry.get("rank") or get_rank_for_wins(wins)[0]
    await interaction.response.send_message(
        f"**{target.display_name}** — побед: **{wins}**, ранг: **{rank_name}**",
        ephemeral=True,
    )


@tree.command(name="add_win", description="Добавить победы и пересчитать ранг")
@app_commands.describe(
    member="Игрок", amount="Сколько побед добавить (можно отрицательное)"
)
async def add_win(
    interaction: discord
