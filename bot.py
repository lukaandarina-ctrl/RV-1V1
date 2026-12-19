import os
import json
import asyncio
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler

import discord
from discord import app_commands
from discord.ext import commands

DATA_FILE = "leaderboard.json"
CRIMSON_COLOR = 0x8B0000


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    Thread(target=server.serve_forever, daemon=True).start()


def load_data() -> dict:
    if not os.path.exists(DATA_FILE):
        return {}
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def save_data(data: dict) -> None:
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_rank(points: int) -> str:
    if points >= 1000:
        return "Apex"
    if points >= 600:
        return "Warlord"
    if points >= 300:
        return "Vanguard"
    if points >= 100:
        return "Enforcer"
    return "Initiate"


def parse_score_delta(score: str) -> int:
    parts = score.replace(" ", "").split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        diff = abs(int(parts[0]) - int(parts[1]))
        return max(10, diff * 10)
    return 25


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


async def delete_invocation_message(interaction: discord.Interaction):
    if interaction.channel is None or not isinstance(
        interaction.channel, (discord.TextChannel, discord.Thread)
    ):
        return
    try:
        async for msg in interaction.channel.history(limit=5):
            if msg.interaction_metadata and msg.interaction_metadata.id == interaction.id:
                await msg.delete()
                break
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        pass


@bot.event
async def on_ready():
    try:
        await bot.tree.sync()
    except discord.HTTPException:
        pass
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.tree.command(name="win", description="Записать результат матча и обновить очки")
@app_commands.describe(
    winner="Победитель",
    loser="Проигравший",
    score="Счёт (например, 3:0)",
    stands="Стенды, на которых проходил бой",
)
async def win_command(
    interaction: discord.Interaction,
    winner: discord.Member,
    loser: discord.Member,
    score: str,
    stands: str,
):
    guild_id = str(interaction.guild_id)
    data = load_data()
    guild_data = data.setdefault(guild_id, {})

    winner_id = str(winner.id)
    loser_id = str(loser.id)
    delta = parse_score_delta(score)

    winner_entry = guild_data.setdefault(
        winner_id, {"name": winner.display_name, "points": 0, "wins": 0, "losses": 0}
    )
    loser_entry = guild_data.setdefault(
        loser_id, {"name": loser.display_name, "points": 0, "wins": 0, "losses": 0}
    )

    winner_entry["name"] = winner.display_name
    winner_entry["points"] += delta
    winner_entry["wins"] += 1

    loser_entry["name"] = loser.display_name
    loser_entry["points"] = max(0, loser_entry["points"] - delta // 2)
    loser_entry["losses"] += 1

    save_data(data)

    embed = discord.Embed(
        title="REMAIN VIOLENT // MATCH LOG",
        color=CRIMSON_COLOR,
    )
    embed.add_field(name="Winner", value=winner.mention, inline=True)
    embed.add_field(name="Loser", value=loser.mention, inline=True)
    embed.add_field(name="Score", value=f"`{score}`", inline=True)
    embed.add_field(name="Stands", value=stands, inline=False)
    embed.add_field(
        name="Points",
        value=f"{winner.mention}: **+{delta}** (итого {winner_entry['points']} | ранг: {get_rank(winner_entry['points'])})",
        inline=False,
    )

    await interaction.response.send_message(embed=embed)
    await asyncio.sleep(1)
    await delete_invocation_message(interaction)


@bot.tree.command(name="leaderboard", description="Показать топ-10 игроков по очкам и рангам")
async def leaderboard_command(interaction: discord.Interaction):
    guild_id = str(interaction.guild_id)
    data = load_data()
    guild_data = data.get(guild_id, {})

    sorted_players = sorted(
        guild_data.items(),
        key=lambda item: item[1].get("points", 0),
        reverse=True,
    )[:10]

    embed = discord.Embed(
        title="TOP 10 // LEADERBOARD",
        color=CRIMSON_COLOR,
    )

    if not sorted_players:
        embed.description = "Пока нет записанных матчей."
    else:
        lines = []
        for idx, (user_id, entry) in enumerate(sorted_players, start=1):
            pts = entry.get("points", 0)
            wins = entry.get("wins", 0)
            losses = entry.get("losses", 0)
            rank = get_rank(pts)
            name = entry.get("name", f"User {user_id}")
            lines.append(f"**{idx}.** <@{user_id}> ({name}) — **{pts} pts** | `{rank}` | {wins}W/{losses}L")
        embed.description = "\n".join(lines)

    await interaction.response.send_message(embed=embed)
    await asyncio.sleep(1)
    await delete_invocation_message(interaction)


if __name__ == "__main__":
    start_health_server()
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set")
    bot.run(token)
