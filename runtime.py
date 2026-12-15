import os
import storage
import meetings
import operations as ops
import sqlite3
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from zoneinfo import ZoneInfo
import discord
from discord.ext import commands
from dotenv import load_dotenv
import configuration as cfg
import usage


# =========================
# CONFIG
# =========================
PRIVATE_GUILD_ID = cfg.PRODUCTION_GUILD
PUBLIC_GUILD_ID = cfg.PUBLIC_GUILD
ALLOWED_GUILD_IDS = [PRIVATE_GUILD_ID, PUBLIC_GUILD_ID]


PUBLIC_PRICE_CATEGORY_ID = 1361004589444239431

SYDNEY_TZ = ZoneInfo("Australia/Sydney")

SPREADSHEET_ID = "15NdYUrKpDQ8_gVktxUvOJ-dWyObgoN4cPpN28XQy8N8"
SHEET_NAME = "warehouse"
VENDOR_SHEET_NAME = "Vendor Locations"
VENDOR_CALIBRATION_SHEET = "Vendor Map Calibration"
VENDOR_MAP_PATH = os.getenv("VENDOR_MAP_PATH", "vendor_map.png")

# Column B = item name, Column D = sale price
ITEM_COLUMN_INDEX = 1
PRICE_COLUMN_INDEX = 3

# Warehouse reset columns
# E = Item Count, I = Daily Reset Count
WAREHOUSE_ITEM_COUNT_COLUMN = 5
WAREHOUSE_DAILY_RESET_COLUMN = 9
WAREHOUSE_RESET_HOUR = 2

mode = cfg.environment()
TOKEN = GOOGLE_SERVICE_ACCOUNT_JSON = None
if mode == "production":
    load_dotenv()

    TOKEN = os.getenv("DISCORD_BOT_TOKEN")
    GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")

    if not TOKEN:
        raise RuntimeError("DISCORD_BOT_TOKEN not found")

    if not GOOGLE_SERVICE_ACCOUNT_JSON:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON not found")

# =========================
# BOT SETUP
# =========================
intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)
meeting_commands = meetings.configure(bot, PRIVATE_GUILD_ID)

# =========================
# DATABASE
# =========================
DATABASE_PATH = ":memory:" if mode == "development" else storage.database_path()
conn = sqlite3.connect(DATABASE_PATH, timeout=30)
conn.execute("PRAGMA busy_timeout=30000")
print(f"SQLite database: {os.path.abspath(DATABASE_PATH)}")
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS grace_timers (
    guild_id INTEGER NOT NULL,
    gang_name TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    channel_id INTEGER NOT NULL
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS bot_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL
)
""")
cursor.execute(
    "INSERT OR IGNORE INTO bot_settings (setting_key, setting_value) VALUES (?, ?)",
    ("ev_available", "no")
)
conn.commit()

# Gang status board persistence
cursor.execute("""CREATE TABLE IF NOT EXISTS gang_statuses (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    category TEXT NOT NULL,
    status TEXT NOT NULL,
    sort_order INTEGER NOT NULL
)""")
initial_gangs = [
    ("GenCorp", "syndicated", "SHOOTING"),
    ("Sinners MC", "syndicated", "SHOOTING"),
    ("Wraith MC", "syndicated", "SHOOTING"),
    ("Santos Cartel", "syndicated", "SHOOTING"),
    ("LaFamilia", "syndicated", "SHOOTING"),
    ("Error", "syndicated", "SHOOTING"),
    ("Vandals", "syndicated", "SHOOTING"),
    ("Kimura", "syndicated", "SHOOTING"),
    ("NOF", "syndicated", "SHOOTING"),
]
# Seed only on first-ever database initialization. If leadership removes all gangs,
# restarting the bot must not silently recreate the default list.
seeded = conn.execute(
    "SELECT 1 FROM bot_settings WHERE setting_key='gang_statuses_initialized'"
).fetchone()
if not seeded:
    if conn.execute("SELECT COUNT(*) FROM gang_statuses").fetchone()[0] == 0:
        conn.executemany(
        "INSERT INTO gang_statuses (name, category, status, sort_order) VALUES (?, ?, ?, ?)",
            [(name, category, status, i) for i, (name, category, status) in enumerate(initial_gangs)]
        )
    conn.execute(
        "INSERT INTO bot_settings (setting_key, setting_value) VALUES (?, ?)",
        ("gang_statuses_initialized", "yes")
    )
conn.commit()

storage.initialize(conn)
db_info = dict(conn.execute("SELECT * FROM bot_settings WHERE setting_key IN ('database_id','starts')"))
print(f"SQLite ID {db_info['database_id']} start {db_info['starts']}")



cfg.configure(conn, PRIVATE_GUILD_ID)
usage.configure(conn)
# =========================
# HELPERS
# =========================
def parse_duration(duration: str) -> timedelta:
    parts = duration.split(":")

    if len(parts) != 3:
        raise ValueError("Use HH:MM:SS format, for example 01:00:00.")

    try:
        hours, minutes, seconds = map(int, parts)
    except ValueError:
        raise ValueError("Hours, minutes, and seconds must all be numbers.")

    if hours < 0 or minutes < 0 or seconds < 0:
        raise ValueError("Time values cannot be negative.")

    if minutes > 59 or seconds > 59:
        raise ValueError("Minutes and seconds must be between 00 and 59.")

    td = timedelta(hours=hours, minutes=minutes, seconds=seconds)

    if td.total_seconds() <= 0:
        raise ValueError("Duration must be greater than 00:00:00.")

    return td


def parse_db_time(end_time_str: str) -> datetime:
    dt = datetime.fromisoformat(end_time_str)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    return dt


def format_remaining(td: timedelta) -> str:
    total_seconds = max(0, int(td.total_seconds()))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return f"{hours:02}:{minutes:02}:{seconds:02}"


def format_discord_time(dt: datetime) -> str:
    return f"<t:{int(dt.timestamp())}:F>"


def get_timer_channel(guild: discord.Guild) -> discord.TextChannel | None:
    channel = guild.get_channel(cfg.channels['timers'])
    return channel if isinstance(channel, discord.TextChannel) else None


def get_compound_status_channel(guild: discord.Guild) -> discord.TextChannel | None:
    channel = guild.get_channel(cfg.channels['compound'])
    return channel if isinstance(channel, discord.TextChannel) else None


def get_kos_channel(guild: discord.Guild) -> discord.TextChannel | None:
    channel = guild.get_channel(cfg.channels['kos'])
    return channel if isinstance(channel, discord.TextChannel) else None


def is_public_price_channel(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return False

    if interaction.guild.id != PUBLIC_GUILD_ID:
        return False

    if not isinstance(interaction.channel, discord.TextChannel):
        return False

    return interaction.channel.category_id == PUBLIC_PRICE_CATEGORY_ID


def make_error_embed(title: str, description: str) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=discord.Color.red()
    )


async def ensure_private_guild(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Invalid Location",
                "This command can only be used in a server."
            ),
            ephemeral=True
        )
        return False

    if interaction.guild.id != PRIVATE_GUILD_ID:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Command Not Allowed Here",
                "This command can only be used in the private server."
            ),
            ephemeral=True
        )
        return False

    return True


async def acknowledge_redirect(interaction: discord.Interaction, action_text: str) -> None:
    await interaction.response.send_message(
        f"✅ {action_text} in <#{cfg.channels['timers']}>.",
        ephemeral=True
    )


async def ensure_private_guild_and_timer_channel(
    interaction: discord.Interaction,
) -> tuple[discord.Guild | None, discord.TextChannel | None]:
    if not await ensure_private_guild(interaction):
        return None, None

    timer_channel = get_timer_channel(interaction.guild)

    if timer_channel is None:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Missing Timer Channel",
                f"I couldn't find <#{cfg.channels['timers']}>."
            ),
            ephemeral=True
        )
        return interaction.guild, None

    return interaction.guild, timer_channel


async def require_gang_leadership(interaction: discord.Interaction) -> bool:
    if not await ensure_private_guild(interaction):
        return False
    member = interaction.user
    if not isinstance(member, discord.Member) or not any(
        cfg.matches(role, "leadership") for role in member.roles
    ):
        await interaction.response.send_message(
            "❌ Only members with the Leadership role can manage gang statuses.", ephemeral=True
        )
        return False
    return True

def record(interaction, action, detail, gang=None):
    entry = conn.execute("INSERT INTO leadership_audit(created,actor,action,detail) VALUES(?,?,?,?)",
                 (int(datetime.now(timezone.utc).timestamp()), interaction.user.id, action, detail))
    if gang is not None:
        ops.index_history(entry.lastrowid, gang)


def log_action(interaction, action, detail):
    with conn:
        record(interaction, action, detail)
