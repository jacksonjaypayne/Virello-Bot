import operations as ops
import json
import asyncio
from datetime import datetime
from datetime import timezone
import discord
from discord.ext import tasks
from discord import app_commands
import gspread
from google.oauth2.service_account import Credentials
from rapidfuzz import process
from rapidfuzz import fuzz
import configuration as cfg
from runtime import GOOGLE_SERVICE_ACCOUNT_JSON, ITEM_COLUMN_INDEX, PRICE_COLUMN_INDEX, PRIVATE_GUILD_ID, SHEET_NAME, SPREADSHEET_ID, SYDNEY_TZ, WAREHOUSE_DAILY_RESET_COLUMN, WAREHOUSE_RESET_HOUR, bot, conn, cursor, ensure_private_guild, is_public_price_channel, log_action, make_error_embed, record


WAREHOUSE_RESET_MINUTE = 0
last_warehouse_reset_date: str | None = None
def is_ev_available() -> bool:
    row = conn.execute(
        "SELECT setting_value FROM bot_settings WHERE setting_key=?",
        ("ev_available",)
    ).fetchone()
    return bool(row and row[0] == "yes")


# =========================
# GOOGLE SHEETS
# =========================
def get_gspread_client() -> gspread.Client:
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    service_account_info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)

    creds = Credentials.from_service_account_info(
        service_account_info,
        scopes=scopes
    )

    return gspread.authorize(creds)


def read_price_list() -> list[tuple[str, str]]:
    client = get_gspread_client()
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    worksheet = spreadsheet.worksheet(SHEET_NAME)

    rows = worksheet.get_all_values()
    items: list[tuple[str, str]] = []

    for row in rows[1:]:
        item = row[ITEM_COLUMN_INDEX].strip() if len(row) > ITEM_COLUMN_INDEX else ""
        price = row[PRICE_COLUMN_INDEX].strip() if len(row) > PRICE_COLUMN_INDEX else ""

        if item and price:
            items.append((item, price))

    return items


async def get_price_list() -> list[tuple[str, str]]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, read_price_list)


def reset_warehouse_daily_counts() -> int:
    client = get_gspread_client()
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    worksheet = spreadsheet.worksheet(SHEET_NAME)

    rows = worksheet.get_all_values()

    updates = []
    updated_count = 0

    for row_num, row in enumerate(rows[1:], start=2):
        daily_reset = (
            row[WAREHOUSE_DAILY_RESET_COLUMN - 1].strip()
            if len(row) >= WAREHOUSE_DAILY_RESET_COLUMN
            else ""
        )

        if not daily_reset:
            continue

        updates.append({
            "range": f"E{row_num}",
            "values": [[daily_reset]]
        })
        updated_count += 1

    if updates:
        worksheet.batch_update(updates, value_input_option="USER_ENTERED")

    return updated_count


async def run_warehouse_daily_reset() -> int:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, reset_warehouse_daily_counts)


@tasks.loop(minutes=1)
async def warehouse_daily_reset_loop() -> None:
    global last_warehouse_reset_date

    now_sydney = datetime.now(SYDNEY_TZ)
    today_key = now_sydney.date().isoformat()

    if (
        now_sydney.hour == WAREHOUSE_RESET_HOUR
        and now_sydney.minute == WAREHOUSE_RESET_MINUTE
        and last_warehouse_reset_date != today_key
    ):
        try:
            updated_count = await run_warehouse_daily_reset()
            last_warehouse_reset_date = today_key
            print(f"Daily warehouse reset complete. Rows updated: {updated_count}")
        except Exception as e:
            ops.report("warehouse_daily_reset_loop", e)
            print(f"Daily warehouse reset failed: {e}")

def build_price_embeds(items: list[tuple[str, str]]) -> list[discord.Embed]:
    embeds: list[discord.Embed] = []

    if not items:
        embed = discord.Embed(
            title="📋 Price List",
            description="No priced items were found in the sheet.",
            color=discord.Color.orange(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(text="Source: Google Sheets")
        return [embed]

    lines = [f"**{item}** — {price}" for item, price in items]

    current_chunk: list[str] = []
    current_length = 0
    max_description_length = 3800

    for line in lines:
        line_length = len(line) + 1

        if current_length + line_length > max_description_length and current_chunk:
            embed = discord.Embed(
                title="📋 Price List" if not embeds else "📋 Price List (cont.)",
                description="\n".join(current_chunk),
                color=discord.Color.blue(),
                timestamp=datetime.now(timezone.utc)
            )
            embed.set_footer(text="Source: Google Sheets")
            embeds.append(embed)

            current_chunk = [line]
            current_length = line_length
        else:
            current_chunk.append(line)
            current_length += line_length

    if current_chunk:
        embed = discord.Embed(
            title="📋 Price List" if not embeds else "📋 Price List (cont.)",
            description="\n".join(current_chunk),
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(text="Source: Google Sheets")
        embeds.append(embed)

    total = len(embeds)

    for i, embed in enumerate(embeds, start=1):
        embed.set_author(name=f"Page {i}/{total} • {len(items)} priced items")

    return embeds

@bot.tree.command(name="warehousereset", description="Manually reset warehouse daily counts")
async def warehousereset_cmd(interaction: discord.Interaction) -> None:
    if not await ensure_private_guild(interaction):
        return

    await interaction.response.defer(ephemeral=True)

    try:
        updated_count = await run_warehouse_daily_reset()
        log_action(interaction, "Warehouse reset", f"{updated_count} items")

        await interaction.followup.send(
            f"✅ Warehouse reset complete. Updated **{updated_count}** item counts from Daily Reset Count.",
            ephemeral=True
        )

    except Exception as e:
        ops.report("warehousereset_cmd", e)
        await interaction.followup.send(
            f"❌ Warehouse reset failed: {e}",
            ephemeral=True
        )

# =========================
# COMMANDS - PUBLIC ONLY
# =========================
@bot.tree.command(name="warehousecost", description="Calculate total warehouse sale price")
@app_commands.describe(
    items="Example: 5 x Lock Picking Tool, 2 x Bullet Crate (5.5) x 100"
)
async def warehousecost_cmd(interaction: discord.Interaction, items: str) -> None:
    if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Invalid Location",
                "This command can only be used in a server text channel."
            ),
            ephemeral=True
        )
        return

    if not is_public_price_channel(interaction):
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Command Not Allowed Here",
                "This command can only be used in the public price category."
            ),
            ephemeral=True
        )
        return

    await interaction.response.defer()

    try:
        price_list = await get_price_list()

        price_lookup = {
            item.lower(): (item, price)
            for item, price in price_list
        }

        requested_items = []
        raw_parts = items.replace("\n", ",").split(",")

        for part in raw_parts:
            part = part.strip()

            if not part:
                continue

            if " x " not in part.lower():
                await interaction.followup.send(
                    f"❌ Could not read `{part}`. Use format like `5 x Lock Picking Tool`."
                )
                return

            quantity_text, item_name = part.split(" x ", 1)

            try:
                quantity = int(quantity_text.strip())
            except ValueError:
                await interaction.followup.send(
                    f"❌ Invalid quantity in `{part}`."
                )
                return

            requested_items.append((quantity, item_name.strip()))

        total = 0
        lines = []

        for quantity, item_name in requested_items:
            item_key = item_name.lower()

            matched = process.extractOne(
                item_key,
                price_lookup.keys(),
                scorer=fuzz.WRatio
            )

            if not matched:
                lines.append(f"❌ **{item_name}** not found.")
                continue

            matched_name, score, _ = matched

            if score < 70:
                lines.append(f"❌ **{item_name}** not found.")
                continue

            display_name, price_text = price_lookup[matched_name]

            clean_price = (
                str(price_text)
                .replace("$", "")
                .replace(",", "")
                .strip()
            )

            try:
                unit_price = int(float(clean_price))
            except ValueError:
                lines.append(f"❌ **{display_name}** has invalid price `{price_text}`.")
                continue

            item_total = quantity * unit_price
            total += item_total

            lines.append(
                f"**{quantity}x {display_name}** "
                f"— ${unit_price:,.0f} each = **${item_total:,.0f}**"
            )

        embed = discord.Embed(
            title="🧾 Warehouse Sale Calculator",
            description="\n".join(lines) if lines else "No items calculated.",
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc)
        )

        embed.add_field(
            name="Total Sale Price",
            value=f"**${total:,.0f}**",
            inline=False
        )

        embed.set_footer(text=f"Calculated by {interaction.user.display_name}")

        await interaction.followup.send(embed=embed)

    except Exception as e:
        ops.report("warehousecost_cmd", e)
        await interaction.followup.send(
            f"❌ Failed to calculate warehouse cost: {e}"
        )


@bot.tree.command(name="evavailable", description="Set EV price list availability (Leadership only)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.describe(available="Allow public /pricelist access?")
@app_commands.choices(available=[
    app_commands.Choice(name="Yes", value="yes"),
    app_commands.Choice(name="No", value="no"),
])
async def evavailable_cmd(
    interaction: discord.Interaction,
    available: app_commands.Choice[str]
) -> None:
    if not await ensure_private_guild(interaction):
        return

    member = interaction.user
    if not isinstance(member, discord.Member) or not any(
        cfg.matches(role, "leadership") for role in member.roles
    ):
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Permission Denied",
                "Only members with the Leadership role can change EV availability."
            ),
            ephemeral=True
        )
        return

    cursor.execute(
        "INSERT INTO bot_settings (setting_key, setting_value) VALUES (?, ?) "
        "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
        ("ev_available", available.value)
    )
    record(interaction, "EV availability", available.value)
    conn.commit()

    enabled = available.value == "yes"
    embed = discord.Embed(
        title="✅ EV Available" if enabled else "🔴 EV Unavailable",
        description=(
            "The public Discord can now use `/pricelist`." if enabled
            else "**EV is currently unavailable**."
        ),
        color=discord.Color.green() if enabled else discord.Color.red(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_footer(text=f"Updated by {member.display_name}")
    await interaction.response.defer(ephemeral=True)
    await interaction.channel.send(embed=embed)
    await interaction.followup.send("✅ EV availability announcement posted in this channel.", ephemeral=True)


@bot.tree.command(name="pricelist", description="Post the current warehouse price list")
async def pricelist_cmd(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Invalid Location",
                "This command can only be used in a server text channel."
            ),
            ephemeral=True
        )
        return

    if not is_public_price_channel(interaction):
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Command Not Allowed Here",
                "The `/pricelist` command can only be used in the public server inside the allowed category."
            ),
            ephemeral=True
        )
        return

    if not is_ev_available():
        embed = discord.Embed(
            title="🔴 EV Unavailable",
            description="**EV is currently unavailable**.",
            color=discord.Color.red(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(text="EV availability status")
        await interaction.response.send_message(embed=embed)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        items = await get_price_list()
        embeds = build_price_embeds(items)

        for embed in embeds:
            await interaction.channel.send(embed=embed)

        await interaction.followup.send(
            f"✅ Posted price list in {interaction.channel.mention}.",
            ephemeral=True
        )

    except json.JSONDecodeError:
        await interaction.followup.send(
            "❌ GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON.",
            ephemeral=True
        )

    except gspread.exceptions.SpreadsheetNotFound:
        await interaction.followup.send(
            "❌ Spreadsheet not found. Check the spreadsheet ID and make sure the sheet is shared with the service account email.",
            ephemeral=True
        )

    except gspread.exceptions.WorksheetNotFound:
        await interaction.followup.send(
            f"❌ Worksheet `{SHEET_NAME}` was not found. Check the tab name exactly.",
            ephemeral=True
        )

    except Exception as e:
        ops.report("pricelist_cmd", e)
        await interaction.followup.send(
            f"❌ Failed to read the price list: {e}",
            ephemeral=True
        )
