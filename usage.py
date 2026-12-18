"""Monthly meeting and rules API metrics. Never store voice, prompts or responses."""
import os
from datetime import datetime, timezone
import discord
from discord import app_commands
import configuration as cfg

db = None


def configure(connection):
    global db
    db = connection
    db.execute("""CREATE TABLE IF NOT EXISTS ai_usage (
        month TEXT, model TEXT, calls INTEGER, failures INTEGER, seconds REAL,
        inputs INTEGER, outputs INTEGER, usd REAL, unpriced INTEGER,
        PRIMARY KEY(month, model))""")


def month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def budget():
    return float(os.getenv("AI_MONTHLY_BUDGET_USD", "5"))


def total(period):
    return db.execute("SELECT coalesce(sum(usd),0) FROM ai_usage WHERE month=?", (period,)).fetchone()[0]


def record(model, seconds, result):
    if db is None:
        return
    period = month()
    data = (result or {}).get("usage") or {}
    inputs, outputs = data.get("input_tokens", 0), data.get("output_tokens", 0)
    cached = (data.get("input_tokens_details") or {}).get("cached_tokens", 0)
    failed = result is None
    usd = None
    if not failed and model == "gpt-transcribe" and seconds:
        usd = seconds / 60 * 0.0045
    elif not failed and model == "gpt-4.1-mini" and {"input_tokens", "output_tokens"} <= data.keys():
        usd = ((inputs - cached)*0.40 + cached*0.10 + outputs*1.60) / 1_000_000
    previous = total(period)
    with db:
        db.execute("""INSERT INTO ai_usage VALUES (?,?,1,?,?,?,?,?,?)
            ON CONFLICT(month, model) DO UPDATE SET calls=calls+1,
            failures=failures+excluded.failures, seconds=seconds+excluded.seconds,
            inputs=inputs+excluded.inputs, outputs=outputs+excluded.outputs,
            usd=usd+excluded.usd, unpriced=unpriced+excluded.unpriced""",
            (period, model, failed, 0 if failed else seconds, inputs, outputs,
             usd or 0, not failed and usd is None))
    for threshold in (1, 0.8):
        if previous < threshold * budget() <= total(period):
            import operations
            operations.errors.append(f"Bot AI estimate reached {threshold:.0%} of the monthly alert budget. Check /aiusage.")
            break


def summary(period):
    return f"{period} UTC • estimated USD {total(period):.4f} / {budget():.2f} alert budget"


@app_commands.command(name="aiusage", description="Leadership: estimated bot AI costs and request counts")
async def aiusage(i: discord.Interaction, period: str = ""):
    if i.guild_id != cfg.guild or not cfg.leader(i.user):
        return await i.response.send_message("Leadership only.", ephemeral=True)
    period = period or month()
    try:
        datetime.strptime(period, "%Y-%m")
    except ValueError:
        return await i.response.send_message("Use YYYY-MM.", ephemeral=True)
    lines = [summary(period)]
    for _, model, calls, failed, seconds, inputs, outputs, usd, unknown in db.execute(
            "SELECT * FROM ai_usage WHERE month=? ORDER BY model", (period,)):
        lines.append(f"**{model}** • {calls} requests ({failed} failed), {seconds/60:.1f} min, "
                     f"{inputs:,} in / {outputs:,} out tokens • USD {usd:.4f} • {unknown} unpriced")
    lines.append("Tracked since v2.2.0. Failed and unpriced requests excluded. Check OpenAI billing for actual charges.")
    await i.response.send_message("\n".join(lines)[:2000], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
