import re
import os
import secrets
import json
import base64
import urllib.error
import threading
import time
from datetime import datetime, timezone

import platform
import subprocess
import urllib.request
from dotenv import load_dotenv
import discord
from discord import app_commands
from discord.ext import tasks
from flask import Flask, jsonify, request
from flask_cors import CORS
from admin_panel import register_admin_routes

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

load_dotenv(BASE_DIR / ".env", override=True)

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
LEADERBOARD_BRIDGE_TOKEN = os.getenv("LEADERBOARD_BRIDGE_TOKEN", "")
ANNOUNCEMENT_BRIDGE_TOKEN = os.getenv("ANNOUNCEMENT_BRIDGE_TOKEN", "")

STARTED_AT = time.monotonic()

app = Flask(__name__)
CORS(app)

# Private owner dashboard and profile-management API.
register_admin_routes(app)

# --------------------------------------------------
# DISCORD CLIENT
# --------------------------------------------------

intents = discord.Intents.default()
intents.members = True
intents.presences = True
intents.guilds = True


class MyClient(discord.Client):
    def __init__(self, *, intents):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # Kzz no longer exposes slash commands. Clear both global and
        # server-specific registrations so old commands disappear from Discord.
        self.tree.clear_commands(guild=None)
        await self.tree.sync()

        if GUILD_ID:
            guild_obj = discord.Object(id=int(GUILD_ID))
            self.tree.clear_commands(guild=guild_obj)
            await self.tree.sync(guild=guild_obj)

        # Presence cannot be changed in setup_hook(): the gateway WebSocket
        # is not connected yet. on_connect/on_ready keep Kzz invisible.
        print("All Kzz slash commands removed; invisible presence will be applied after gateway connection.")


client = MyClient(intents=intents)

# --------------------------------------------------
# GUILD DATA
# --------------------------------------------------

guild_data = {
    "total_members": 0,
    "online_members": 0,
    "bot_count": 0,
    "members": []
}

data_lock = threading.Lock()

LEADERBOARD_DATA_FILE = BASE_DIR / "leaderboards.json"
leaderboard_data = {
    "levels": [],
    "points": [],
    "achievements": [],
    "updated_at": None,
}
try:
    if LEADERBOARD_DATA_FILE.exists():
        with LEADERBOARD_DATA_FILE.open("r", encoding="utf-8") as leaderboard_file:
            saved_leaderboards = json.load(leaderboard_file)
        if isinstance(saved_leaderboards, dict):
            for category in ("levels", "points", "achievements"):
                entries = saved_leaderboards.get(category, [])
                if isinstance(entries, list):
                    leaderboard_data[category] = entries[:3]
            leaderboard_data["updated_at"] = saved_leaderboards.get("updated_at")
except (OSError, json.JSONDecodeError) as error:
    print(f"Could not load saved leaderboard snapshots: {error}")
leaderboard_lock = threading.Lock()


def get_guild():
    if GUILD_ID:
        return client.get_guild(int(GUILD_ID))

    return client.guilds[0] if client.guilds else None


def record_community_event(event_type, member, details=""):
    """Store a minimal community event; never stores message content."""
    path = os.environ.get("PROFILE_DB_PATH") or str(
        BASE_DIR / "dreamy-cascade-profiles.sqlite3"
    )
    now = datetime.now(timezone.utc).isoformat()
    display_name = getattr(member, "display_name", None) or getattr(member, "name", "A member")
    try:
        import sqlite3
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with sqlite3.connect(path, timeout=15) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS activity_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    member_id TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                "INSERT INTO activity_events (event_type, member_id, display_name, details, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (event_type, str(getattr(member, "id", "")), display_name[:100], details[:200], now),
            )
            if event_type in ("join", "milestone"):
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS announcements (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        body TEXT NOT NULL,
                        created_by TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )"""
                )
                title = "A new face joined Dreamy Cascade!" if event_type == "join" else "Community milestone reached!"
                body = f"{display_name} joined the community. Welcome them!" if event_type == "join" else details
                connection.execute(
                    "INSERT INTO announcements (title, body, created_by, created_at) VALUES (?, ?, ?, ?)",
                    (title, body, "system", now),
                )
                connection.execute("DELETE FROM announcements WHERE id NOT IN (SELECT id FROM announcements ORDER BY id DESC LIMIT 100)")
            connection.commit()
    except Exception as error:
        print(f"Could not record community event: {error}")


def record_guild_snapshot(guild):
    path = os.environ.get("PROFILE_DB_PATH") or str(
        BASE_DIR / "dreamy-cascade-profiles.sqlite3"
    )
    try:
        import sqlite3
        members = list(guild.members)
        total = sum(1 for member in members if not member.bot)
        online = sum(1 for member in members if not member.bot and member.status != discord.Status.offline)
        bots = sum(1 for member in members if member.bot)
        now = datetime.now(timezone.utc).isoformat()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with sqlite3.connect(path, timeout=15) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS guild_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    total_members INTEGER NOT NULL,
                    online_members INTEGER NOT NULL,
                    bot_count INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL
                )"""
            )
            connection.execute(
                "INSERT INTO guild_snapshots (total_members, online_members, bot_count, recorded_at) VALUES (?, ?, ?, ?)",
                (total, online, bots, now),
            )
            connection.execute(
                "DELETE FROM guild_snapshots WHERE id NOT IN (SELECT id FROM guild_snapshots ORDER BY id DESC LIMIT 2016)"
            )
            connection.commit()
    except Exception as error:
        print(f"Could not record guild analytics: {error}")


def refresh_member_data(guild):
    members = list(guild.members)
    member_list = []

    online_count = sum(
        1 for member in members
        if not member.bot
        and member.status != discord.Status.offline
    )

    bot_count = sum(
        1 for member in members
        if member.bot
    )

    for member in members:
        member_list.append({
            "id": str(member.id),
            "username": member.name,
            "display_name": member.display_name,
            "avatar_url": str(member.display_avatar.url),
            "status": str(member.status),
            "bot": member.bot,
            # Include each assigned role's live hierarchy position so the
            # website can place each person under their highest listed role.
            "roles": [
                {
                    "id": str(role.id),
                    "name": role.name,
                    "position": role.position
                }
                for role in member.roles
                if role != guild.default_role
            ]
        })

    with data_lock:
        guild_data["total_members"] = (
            guild.member_count or len(members)
        )
        guild_data["online_members"] = online_count
        guild_data["bot_count"] = bot_count
        guild_data["members"] = member_list


async def update_guild_data():
    guild = get_guild()

    if guild is None:
        print("ERROR: Could not find the configured Discord server.")
        return

    try:
        await guild.chunk(cache=True)
        refresh_member_data(guild)

        print(
            f"Loaded {len(guild_data['members'])} members "
            f"from {guild.name}"
        )

    except Exception as error:
        print(f"Failed to update members: {error}")
        print(f"Failed to update member data: {error}")


@tasks.loop(seconds=5)
async def cached_guild_refresh_loop():
    guild = get_guild()
    if guild is not None:
        # Read the gateway-maintained cache; do not request a fresh chunk every 5 seconds.
        refresh_member_data(guild)


@cached_guild_refresh_loop.before_loop
async def before_cached_guild_refresh():
    await client.wait_until_ready()


@tasks.loop(minutes=15)
async def guild_snapshot_loop():
    guild = get_guild()
    if guild is not None:
        # Keep historical member analytics without posting health-check embeds.
        record_guild_snapshot(guild)


@guild_snapshot_loop.before_loop
async def before_guild_snapshot_loop():
    await client.wait_until_ready()


# --------------------------------------------------
# All slash-command handlers have been removed.

# --------------------------------------------------
# DISCORD EVENTS
# --------------------------------------------------

@client.event
async def on_connect():
    # Kzz intentionally stays invisible during startup and every reconnect.
    await client.change_presence(status=discord.Status.invisible)


@client.event
async def on_ready():
    # Keep Kzz invisible even after all hosted services are fully operational.
    await client.change_presence(status=discord.Status.invisible)
    print(f"Logged in as {client.user}")

    await update_guild_data()

    # Start background member-cache refresh without posting health-check embeds.
    if not cached_guild_refresh_loop.is_running():
        cached_guild_refresh_loop.start()
    if not guild_snapshot_loop.is_running():
        guild_snapshot_loop.start()

    await client.change_presence(status=discord.Status.invisible)


@client.event
async def on_member_join(member):
    guild = get_guild()

    if guild and member.guild.id == guild.id:
        refresh_member_data(guild)
        if not member.bot:
            record_community_event("join", member)
            human_count = sum(1 for item in guild.members if not item.bot)
            if human_count in (100, 250, 500, 750, 1000, 1500, 2000, 3000, 5000):
                path = os.environ.get("PROFILE_DB_PATH") or str(BASE_DIR / "dreamy-cascade-profiles.sqlite3")
                import sqlite3
                with sqlite3.connect(path, timeout=15) as connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS announced_milestones (milestone INTEGER PRIMARY KEY, announced_at TEXT NOT NULL)")
                    inserted = connection.execute(
                        "INSERT OR IGNORE INTO announced_milestones (milestone, announced_at) VALUES (?, ?)",
                        (human_count, datetime.now(timezone.utc).isoformat())
                    ).rowcount
                    connection.commit()
                if inserted:
                    record_community_event("milestone", member, f"We've reached {human_count:,} members! Thank you for being part of Dreamy Cascade ♡")


@client.event
async def on_member_remove(member):
    guild = get_guild()

    if guild and member.guild.id == guild.id:
        refresh_member_data(guild)
        if not member.bot:
            record_community_event("leave", member, "A member left the community.")


@client.event
async def on_member_update(before, after):
    guild = get_guild()

    if guild and after.guild.id == guild.id:
        refresh_member_data(guild)


@client.event
async def on_presence_update(before, after):
    guild = get_guild()

    if guild and after.guild.id == guild.id:
        refresh_member_data(guild)


# --------------------------------------------------
# FLASK API
# --------------------------------------------------

@app.route("/")
def home():
    return "Dreamy Cascade is active!"


@app.route("/api/leaderboards", methods=["GET", "POST"])
def leaderboard_api():
    if request.method == "GET":
        with leaderboard_lock:
            return jsonify(leaderboard_data)

    if not LEADERBOARD_BRIDGE_TOKEN:
        return jsonify({"error": "Leaderboard bridge is not configured."}), 503

    supplied_token = request.headers.get("Authorization", "")
    expected_token = "Bearer " + LEADERBOARD_BRIDGE_TOKEN
    if not secrets.compare_digest(supplied_token, expected_token):
        return jsonify({"error": "Unauthorized."}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object."}), 400

    category = payload.get("category")
    if category not in ("levels", "points", "achievements"):
        return jsonify({"error": "Unknown leaderboard category."}), 400

    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list) or len(raw_entries) > 3:
        return jsonify({"error": "Entries must be a list containing at most three players."}), 400

    clean_entries = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            return jsonify({"error": "Each entry must be an object."}), 400
        name = str(entry.get("name", "Dreamer")).strip()[:80]
        try:
            score = max(0, int(entry.get("score", 0)))
        except (TypeError, ValueError):
            return jsonify({"error": "Scores must be whole numbers."}), 400
        if not name:
            name = "Dreamer"
        clean_entries.append({"name": name, "score": score})

    updated_at = str(payload.get("updated_at", ""))[:40] or datetime.now(timezone.utc).isoformat()
    with leaderboard_lock:
        leaderboard_data[category] = clean_entries
        leaderboard_data["updated_at"] = updated_at
        try:
            temporary_path = str(LEADERBOARD_DATA_FILE) + ".tmp"
            with open(temporary_path, "w", encoding="utf-8") as leaderboard_file:
                json.dump(leaderboard_data, leaderboard_file, indent=2)
            os.replace(temporary_path, LEADERBOARD_DATA_FILE)
        except OSError as error:
            print(f"Could not persist leaderboard snapshot: {error}")

    return jsonify({"ok": True, "category": category, "entries_received": len(clean_entries)})


@app.route("/api/bridge/announcements", methods=["POST"])
def bridge_announcement():
    """Publish a website announcement submitted by an authorized companion bot."""
    if not ANNOUNCEMENT_BRIDGE_TOKEN:
        return jsonify({"error": "Announcement bridge is not configured."}), 503

    supplied_token = request.headers.get("Authorization", "")
    expected_token = "Bearer " + ANNOUNCEMENT_BRIDGE_TOKEN
    if not secrets.compare_digest(supplied_token, expected_token):
        return jsonify({"error": "Unauthorized."}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a JSON object."}), 400

    announcement_type = payload.get("type", "announcement")
    if announcement_type not in ("announcement", "update"):
        return jsonify({"error": "Type must be 'announcement' or 'update'."}), 400

    title = payload.get("title", "")
    body = payload.get("body", "")
    subtitle = payload.get("subtitle", "")
    if not all(isinstance(value, str) for value in (title, body, subtitle)):
        return jsonify({"error": "Title, subtitle, and body must be text."}), 400

    title = title.strip()
    body = body.strip()
    subtitle = subtitle.strip()
    if not title or len(title) > 100:
        return jsonify({"error": "Title must be between 1 and 100 characters."}), 400
    if not body or len(body) > 2000:
        return jsonify({"error": "Message must be between 1 and 2000 characters."}), 400
    if len(subtitle) > 55:
        return jsonify({"error": "Subtitle must be 55 characters or fewer."}), 400

    database_path = os.environ.get("PROFILE_DB_PATH") or str(
        BASE_DIR / "dreamy-cascade-profiles.sqlite3"
    )
    created_at = datetime.now(timezone.utc).isoformat()
    category_label = "Announcement" if announcement_type == "announcement" else "Website Update"
    display_subtitle = category_label if not subtitle else f"{category_label} · {subtitle}"

    try:
        import sqlite3
        os.makedirs(os.path.dirname(database_path) or ".", exist_ok=True)
        with sqlite3.connect(database_path, timeout=15) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS announcements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    subtitle TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(announcements)"
                ).fetchall()
            }
            if "subtitle" not in columns:
                connection.execute(
                    "ALTER TABLE announcements ADD COLUMN subtitle TEXT NOT NULL DEFAULT ''"
                )
            cursor = connection.execute(
                "INSERT INTO announcements (title, subtitle, body, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (title, display_subtitle, body, "Miyu", created_at),
            )
            connection.execute(
                "DELETE FROM announcements WHERE id NOT IN "
                "(SELECT id FROM announcements ORDER BY id DESC LIMIT 100)"
            )
            connection.commit()

        return jsonify({
            "ok": True,
            "published": True,
            "announcement": {
                "id": cursor.lastrowid,
                "type": announcement_type,
                "title": title,
                "subtitle": display_subtitle,
                "body": body,
                "created_at": created_at,
            },
        }), 201
    except Exception as error:
        print(f"Could not publish companion announcement: {error}")
        return jsonify({"error": "The announcement could not be saved."}), 500


@app.route("/api/guild-data")
def get_guild_data():
    with data_lock:
        return jsonify({
            "total_members": guild_data["total_members"],
            "online_members": guild_data["online_members"],
            "bot_count": guild_data["bot_count"],
            "members": guild_data["members"]
        })


# --------------------------------------------------
# STARTUP
# --------------------------------------------------

def publish_api_config(public_url):
    """Publish the current Quick Tunnel URL for the GitHub Pages website."""
    token = os.getenv("GITHUB_TOKEN")
    repository = os.getenv("GITHUB_REPOSITORY", "kzzlolz/dreamy-cascade")
    branch = os.getenv("GITHUB_BRANCH", "main")
    config_path = "api-config.json"

    if not token:
        print(
            "WARNING: GITHUB_TOKEN is not configured; "
            "the website API URL will not update automatically."
        )
        return False

    api_url = f"https://api.github.com/repos/{repository}/contents/{config_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Dreamy-Cascade-Kzz",
    }

    try:
        existing_sha = None
        request = urllib.request.Request(
            f"{api_url}?ref={branch}",
            headers=headers,
            method="GET",
        )

        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                existing = json.loads(response.read().decode("utf-8"))
                existing_sha = existing.get("sha")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise

        config = json.dumps(
            {"apiBaseUrl": public_url},
            indent=2,
        )

        payload = {
            "message": "Update Dreamy Cascade API tunnel URL",
            "content": base64.b64encode(
                config.encode("utf-8")
            ).decode("ascii"),
            "branch": branch,
        }

        if existing_sha:
            payload["sha"] = existing_sha

        update_request = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                **headers,
                "Content-Type": "application/json",
            },
            method="PUT",
        )

        with urllib.request.urlopen(update_request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))

        print(
            "Website API URL published to GitHub successfully. "
            f"Commit: {result.get('commit', {}).get('sha', 'created')}"
        )
        return True

    except Exception as error:
        print(f"ERROR: Could not publish website API URL: {error}")
        return False


def run_discord():
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing.")

    client.run(TOKEN)




if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))

    # Start Discord bot
    discord_thread = threading.Thread(
        target=run_discord,
        daemon=True
    )
    discord_thread.start()

    # Download Cloudflare Tunnel if needed
    cloudflared_path = BASE_DIR / "cloudflared"

    if not cloudflared_path.exists():
        print("Downloading Cloudflare Tunnel...")

        architecture = platform.machine().lower()

        if architecture in ("x86_64", "amd64"):
            binary_name = "cloudflared-linux-amd64"
        elif architecture in ("aarch64", "arm64"):
            binary_name = "cloudflared-linux-arm64"
        else:
            raise RuntimeError(
                f"Unsupported architecture: {architecture}"
            )

        download_url = (
            "https://github.com/cloudflare/cloudflared/releases/latest/download/"
            + binary_name
        )

        urllib.request.urlretrieve(
            download_url,
            cloudflared_path
        )

        cloudflared_path.chmod(0o755)

        print("Cloudflare Tunnel downloaded!")

    # Start Cloudflare Quick Tunnel
    print(f"Starting Cloudflare Tunnel on port {port}...")

    tunnel_process = subprocess.Popen(
        [
            str(cloudflared_path),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{port}",
            "--no-autoupdate"
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1
    )

    # Detect the generated URL automatically
    def watch_tunnel():
        for line in tunnel_process.stdout:
            print("[Cloudflare]", line, end="", flush=True)

            match = re.search(
                r"https://[a-zA-Z0-9-]+\.trycloudflare\.com",
                line
            )

            if match:
                public_url = match.group(0)

                callback_url = (
                    public_url + "/auth/discord/callback"
                )

                os.environ["DISCORD_REDIRECT_URI"] = callback_url

                print("\n================================")
                print("DREAMY CASCADE PUBLIC URL:")
                print(public_url)
                print("DISCORD OAUTH CALLBACK:")
                print(callback_url)
                print("================================\n")

                publish_api_config(public_url)

    threading.Thread(
        target=watch_tunnel,
        daemon=True
    ).start()

    # Start Flask
    try:
        app.run(
            host="0.0.0.0",
            port=port,
            use_reloader=False
        )
    finally:
        tunnel_process.terminate()

