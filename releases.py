"""Publish one notice per deployed revision and keep a local history."""
import asyncio
import os
import re
from pathlib import Path
import discord
from discord import app_commands
import configuration as cfg

VERSION = "2.2.1"
lock = asyncio.Lock()


def entry():
    sha = os.getenv("RAILWAY_GIT_COMMIT_SHA", "")[:8]
    build = VERSION + ("+" + sha if re.fullmatch("[a-f0-9]{8}", sha) else "")
    notes = Path(__file__).with_name("CHANGELOG.md").read_text(encoding="utf-8-sig")
    section = notes.partition("## " + VERSION + "\n")[2].split("\n## ")[0].strip()
    return build, section or "Maintenance update."


async def announce(bot, db, guild_id):
    async with lock:
        build, notes = entry()
        key = "release:" + build
        if db.execute("SELECT 1 FROM bot_settings WHERE setting_key=?", (key,)).fetchone():
            return
        target = bot.get_channel(cfg.channels.get("releases", cfg.channels["admin_commands"]))
        if not target or target.guild.id != guild_id:
            raise RuntimeError("Release channel unavailable")
        previous = db.execute("SELECT setting_key FROM bot_settings WHERE setting_key LIKE ? ORDER BY rowid DESC LIMIT 1",
                              ("release:" + VERSION + "+%",)).fetchone()
        if previous:
            old = previous[0].split("+")[-1]
            new = build.split("+")[-1]
            notes = f"Changes since the previous build\n<https://github.com/jacksonjaypayne/Virello-Bot/compare/{old}...{new}>"
        await target.send(f"**Virello v{build} is online**\n{notes[:1700]}", allowed_mentions=discord.AllowedMentions.none())
        with db:
            db.execute("INSERT OR IGNORE INTO bot_settings VALUES (?,?)", (key, notes[:1700]))
        print(f"Release {build} announced")


@app_commands.command(name="changelog", description="Show recent bot releases")
async def changelog(i: discord.Interaction):
    rows = cfg.db.execute("""SELECT setting_key, setting_value FROM bot_settings
        WHERE setting_key LIKE 'release:%' ORDER BY rowid DESC LIMIT 5""")
    text = "\n\n".join(f"**v{key[8:]}**\n{notes}" for key, notes in rows)
    await i.response.send_message(text[:2000] or entry()[1][:1900], ephemeral=True,
                                  allowed_mentions=discord.AllowedMentions.none())
