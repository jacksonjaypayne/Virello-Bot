import operations as ops
import asyncio
import io
import math
from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont
import discord
from discord import app_commands
import gspread
import configuration as cfg
from runtime import PRIVATE_GUILD_ID, SPREADSHEET_ID, VENDOR_CALIBRATION_SHEET, VENDOR_MAP_PATH, VENDOR_SHEET_NAME, bot, conn, ensure_private_guild, log_action, require_gang_leadership
from warehouse import get_gspread_client


# =========================
# HISTORICAL VENDOR MAP
# =========================
# Uses the same service account and spreadsheet as the warehouse.
# Map calibration is intentionally required before rendering markers.
VENDOR_HEADERS = ["Vendor Name", "X", "Y", "Z", "Description", "Image Channel ID", "Image Message ID", "Door Type", "Location"]
CALIBRATION_HEADERS = ["World X", "World Y", "Pixel X", "Pixel Y"]


def vendor_sheet():
    spreadsheet = get_gspread_client().open_by_key(SPREADSHEET_ID)
    try:
        ws = spreadsheet.worksheet(VENDOR_SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=VENDOR_SHEET_NAME, rows=500, cols=9)
        ws.update(range_name="A1:I1", values=[VENDOR_HEADERS])
    return ws


def calibration_sheet():
    spreadsheet = get_gspread_client().open_by_key(SPREADSHEET_ID)
    try:
        ws = spreadsheet.worksheet(VENDOR_CALIBRATION_SHEET)
    except gspread.exceptions.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=VENDOR_CALIBRATION_SHEET, rows=20, cols=4)
        ws.update(range_name="A1:D1", values=[CALIBRATION_HEADERS])
    return ws


def vendor_records():
    records = []
    for index, row in enumerate(vendor_sheet().get_all_values()[1:], start=2):
        if not row or not row[0].strip():
            continue
        values = (row + [""] * 9)[:9]
        try:
            records.append({"row": index, "name": values[0].strip(),
                            "x": float(values[1]), "y": float(values[2]),
                            "z": float(values[3]) if values[3] else 0.0,
                            "description": values[4],
                            "image_channel_id": values[5].strip(),
                            "image_message_id": values[6].strip(),
                            "door_type": values[7].strip(),
                            "location": values[8].strip()})
        except ValueError:
            print(f"Skipping invalid vendor row {index}")
    return records


def find_vendor(records, name):
    return next((v for v in records if v["name"].casefold() == name.strip().casefold()), None)


def get_calibration():
    anchors = []
    for row in calibration_sheet().get_all_values()[1:]:
        if len(row) >= 4 and all(v.strip() for v in row[:4]):
            anchors.append(tuple(float(v) for v in row[:4]))
    if len(anchors) < 2:
        raise ValueError("Map not calibrated. Leadership must run /vendorcalibrate with two known points.")
    a, b = anchors[:2]
    if abs(a[0] - b[0]) < 1 or abs(a[1] - b[1]) < 1:
        raise ValueError("Calibration anchors need different world X and Y coordinates.")
    return a, b


def vendor_pixel(x, y, anchors):
    a, b = anchors
    px = a[2] + (x - a[0]) * (b[2] - a[2]) / (b[0] - a[0])
    py = a[3] + (y - a[1]) * (b[3] - a[3]) / (b[1] - a[1])
    return round(px), round(py)


def draw_vendor_map(records):
    anchors = get_calibration()
    with Image.open(VENDOR_MAP_PATH) as source:
        canvas = source.convert("RGBA")
    # Render markers at 5x resolution, then downsample to the ORIGINAL map size.
    # This smooths the tiny circles and numbers without resizing the final PNG.
    scale = 5
    hi = Image.new("RGBA", (canvas.width * scale, canvas.height * scale), (0, 0, 0, 0))
    overlay = ImageDraw.Draw(hi)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 8 * scale)
    except OSError:
        font = ImageFont.load_default(size=8 * scale)
    placed, outside = [], []
    for i, vendor in enumerate(records, start=1):
        px, py = vendor_pixel(vendor["x"], vendor["y"], anchors)
        if not (0 <= px < canvas.width and 0 <= py < canvas.height):
            outside.append(vendor["name"])
            continue
        cx, cy = px * scale, py * scale
        radius = 6 * scale  # unchanged final marker diameter (12 pixels)
        overlay.ellipse((cx-radius, cy-radius, cx+radius, cy+radius),
                        fill=(8, 12, 8, 255), outline=(255, 35, 35, 255), width=2*scale)
        label = str(i)
        marker_font = font
        if len(label) > 1:
            try:
                marker_font = ImageFont.truetype("DejaVuSans-Bold.ttf", round(5.6 * scale))
            except OSError:
                marker_font = ImageFont.load_default(size=round(5.6 * scale))
        bounds = overlay.textbbox((0, 0), label, font=marker_font, stroke_width=0)
        text_x = cx - (bounds[2]-bounds[0])/2
        text_y = cy - (bounds[3]-bounds[1])/2 - bounds[1]
        overlay.text((text_x, text_y), label, font=marker_font, fill=(255, 255, 255, 255),
                     stroke_width=0)
        placed.append((i, vendor))
    marker_layer = hi.resize(canvas.size, Image.Resampling.LANCZOS)
    canvas = Image.alpha_composite(canvas, marker_layer)
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    output.seek(0)
    return output, placed, outside


def build_vendor_embeds(placed, outside, total_saved):
    """Put the numbered legend in a second embed, underneath the map image."""
    map_embed = discord.Embed(
        title="📍 Historical Vendor Map",
        description="Historical vendor positions plotted from Google Sheets.",
        color=discord.Color.green(),
    )
    map_embed.set_image(url="attachment://vendor_locations.png")

    legend_lines = [
        f"**{number}** — {discord.utils.escape_markdown(vendor['name'])}"
        for number, vendor in placed
    ]
    if not legend_lines:
        legend_lines = ["No visible vendor markers."]
    if outside:
        legend_lines.append(f"⚠️ {len(outside)} location(s) outside the map.")

    # Discord permits up to 10 embeds per message and 4096 chars per description.
    # Use up to 9 legend pages, retaining all marker numbers in the list.
    pages = []
    current = []
    current_length = 0
    for line in legend_lines:
        if current and current_length + len(line) + 1 > 3900:
            pages.append("\n".join(current))
            current = []
            current_length = 0
        current.append(line)
        current_length += len(line) + 1
    if current:
        pages.append("\n".join(current))
    if len(pages) > 9:
        pages = pages[:9]
        pages[-1] += "\n⚠️ Additional entries omitted from legend."

    embeds = [map_embed]
    for page_number, page in enumerate(pages, 1):
        title = "🔢 Vendor Legend" if page_number == 1 else f"🔢 Vendor Legend ({page_number})"
        legend_embed = discord.Embed(title=title, description=page, color=discord.Color.green())
        if page_number == len(pages):
            legend_embed.set_footer(text=f"{len(placed)} plotted • {total_saved} saved • Google Sheets")
        embeds.append(legend_embed)
    return embeds


async def publish_vendor_map() -> str:
    """Maintain a single map post in the configured private-server channel."""
    if not cfg.channels['vendor_map']:
        return "Map saved, but cfg.channels['vendor_map'] is not configured."
    channel = bot.get_channel(cfg.channels['vendor_map'])
    if channel is None:
        channel = await bot.fetch_channel(cfg.channels['vendor_map'])
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != PRIVATE_GUILD_ID:
        raise ValueError("Vendor map channel must be a text channel in the private Discord.")
    records = await asyncio.to_thread(vendor_records)
    if records:
        output, placed, outside = await asyncio.to_thread(draw_vendor_map, records)
    else:
        # Empty maps still replace the previous image after the last vendor is removed.
        def blank_map():
            with Image.open(VENDOR_MAP_PATH) as im:
                buffer = io.BytesIO()
                im.convert("RGBA").save(buffer, "PNG")
                buffer.seek(0)
                return buffer
        output = await asyncio.to_thread(blank_map)
        placed, outside = [], []
    embeds = build_vendor_embeds(placed, outside, len(records))
    # Edit only the explicitly configured message; never create duplicates.
    try:
        message = await channel.fetch_message(cfg.messages['vendor_map'])
    except discord.NotFound as exc:
        raise ValueError(
            f"Vendor map message {cfg.messages['vendor_map']} was not found in "
            f"channel {cfg.channels['vendor_map']}. No replacement was posted."
        ) from exc
    if bot.user is None or message.author.id != bot.user.id:
        raise ValueError("Configured vendor map message was not authored by this bot.")
    attachment = discord.File(output, filename="vendor_locations.png")
    await message.edit(embeds=embeds, attachments=[attachment])
    conn.execute("INSERT INTO bot_settings(setting_key, setting_value) VALUES (?, ?) "
                 "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
                 ("vendor_map_message_id", str(message.id)))
    conn.commit()
    return f"Updated vendor map: {message.jump_url}"


async def notify_vendor_map_update(interaction: discord.Interaction, result: str):
    log_action(interaction, interaction.command.name, getattr(interaction.namespace, "name", None) or "Map calibration")
    try:
        result += "\n" + await publish_vendor_map()
    except Exception as exc:
        ops.report("notify_vendor_map_update", exc)
        print(f"Vendor map publishing failed: {type(exc).__name__}: {exc}")
        result += f"\n⚠️ Vendor saved in Google Sheets, but map publishing failed: {exc}"
    await interaction.followup.send(result, ephemeral=True)


async def vendor_leadership(interaction: discord.Interaction) -> bool:
    return await require_gang_leadership(interaction)


async def vendor_choices(interaction: discord.Interaction, current: str):
    if interaction.guild_id != PRIVATE_GUILD_ID:
        return []
    try:
        records = await asyncio.to_thread(vendor_records)
        return [app_commands.Choice(name=v["name"][:100], value=v["name"][:100])
                for v in records if current.casefold() in v["name"].casefold()][:25]
    except Exception as exc:
        ops.report("vendor_choices", exc)
        print(f"Vendor autocomplete failed: {exc}")
        return []


@app_commands.command(name="vendoradd", description="Save an old vendor location (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.describe(name="Unique vendor name", x="GTA world X", y="GTA world Y",
                       z="GTA world Z (optional)", description="Optional location notes",
                       door_type="Door type (e.g. Single, Double)", location="Suburb or area")
async def vendoradd_cmd(interaction: discord.Interaction, name: str, x: float, y: float,
                        z: float = 0.0, description: str = "",
                        door_type: str = "", location: str = ""):
    if not await vendor_leadership(interaction):
        return
    name = name.strip()
    if not 1 <= len(name) <= 80 or len(description) > 300 or len(door_type) > 100 or len(location) > 100 or not all(map(math.isfinite, (x, y, z))):
        await interaction.response.send_message("❌ Invalid name, description or coordinates.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        def save():
            records = vendor_records()
            if find_vendor(records, name):
                return False
            vendor_sheet().append_row([name, x, y, z, description, "", "", door_type.strip(), location.strip()], value_input_option="RAW")
            return True
        created = await asyncio.to_thread(save)
        if created:
            await notify_vendor_map_update(interaction, f"✅ Saved **{discord.utils.escape_markdown(name)}** at ({x}, {y}, {z}).")
        else:
            await interaction.followup.send("❌ A vendor with that name already exists.", ephemeral=True)
    except Exception as exc:
        ops.report("vendoradd_cmd", exc)
        await interaction.followup.send(f"❌ Could not save vendor: {exc}", ephemeral=True)


@app_commands.command(name="vendorlist", description="List historical vendor locations")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
async def vendorlist_cmd(interaction: discord.Interaction):
    if not await ensure_private_guild(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        records = await asyncio.to_thread(vendor_records)
        if not records:
            await interaction.followup.send("No vendors have been saved yet.", ephemeral=True)
            return
        lines = [f"**{i}. {discord.utils.escape_markdown(v['name'])}** — X: {v['x']:g}, Y: {v['y']:g}, Z: {v['z']:g}"
                 for i, v in enumerate(records, 1)]
        chunks, chunk = [], ""
        for line in lines:
            if len(chunk) + len(line) + 1 > 1800:
                chunks.append(chunk)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            chunks.append(chunk)
        for text in chunks[:10]:
            await interaction.followup.send(text, ephemeral=True)
    except Exception as exc:
        ops.report("vendorlist_cmd", exc)
        await interaction.followup.send(f"❌ Could not load vendors: {exc}", ephemeral=True)


@app_commands.command(name="vendorremove", description="Delete a saved vendor (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.autocomplete(name=vendor_choices)
async def vendorremove_cmd(interaction: discord.Interaction, name: str):
    if not await vendor_leadership(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        def remove():
            record = find_vendor(vendor_records(), name)
            if not record:
                return False
            vendor_sheet().delete_rows(record["row"])
            return True
        removed = await asyncio.to_thread(remove)
        if removed:
            await notify_vendor_map_update(interaction, "✅ Vendor removed.")
        else:
            await interaction.followup.send("❌ Vendor not found.", ephemeral=True)
    except Exception as exc:
        ops.report("vendorremove_cmd", exc)
        await interaction.followup.send(f"❌ Could not remove vendor: {exc}", ephemeral=True)


@app_commands.command(name="vendoredit", description="Update an existing vendor (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.autocomplete(name=vendor_choices)
async def vendoredit_cmd(interaction: discord.Interaction, name: str, x: float, y: float,
                         z: float = 0.0, description: str = "",
                         door_type: str | None = None, location: str | None = None):
    if not await vendor_leadership(interaction):
        return
    if (len(description) > 300 or (door_type is not None and len(door_type) > 100)
            or (location is not None and len(location) > 100)
            or not all(map(math.isfinite, (x, y, z)))):
        await interaction.response.send_message("❌ Invalid coordinates or description.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        def update():
            record = find_vendor(vendor_records(), name)
            if not record:
                return False
            vendor_sheet().update(range_name=f"A{record['row']}:E{record['row']}",
                                  values=[[record["name"], x, y, z, description]],
                                  value_input_option="RAW")
            if door_type is not None or location is not None:
                vendor_sheet().update(
                    range_name=f"H{record['row']}:I{record['row']}",
                    values=[[record["door_type"] if door_type is None else door_type.strip(),
                             record["location"] if location is None else location.strip()]],
                    value_input_option="RAW")
            return True
        updated = await asyncio.to_thread(update)
        if updated:
            await notify_vendor_map_update(interaction, "✅ Vendor updated.")
        else:
            await interaction.followup.send("❌ Vendor not found.", ephemeral=True)
    except Exception as exc:
        ops.report("vendoredit_cmd", exc)
        await interaction.followup.send(f"❌ Could not update vendor: {exc}", ephemeral=True)


@app_commands.command(name="vendorcalibrate", description="Set two GTA-to-map reference points (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.describe(x1="First GTA X", y1="First GTA Y", px1="First map pixel X",
                       py1="First map pixel Y", x2="Second GTA X", y2="Second GTA Y",
                       px2="Second map pixel X", py2="Second map pixel Y")
async def vendorcalibrate_cmd(interaction: discord.Interaction,
                              x1: float, y1: float, px1: int, py1: int,
                              x2: float, y2: float, px2: int, py2: int):
    if not await vendor_leadership(interaction):
        return
    if (abs(x2-x1) < 1 or abs(y2-y1) < 1 or
            not all(map(math.isfinite, (x1, y1, x2, y2)))):
        await interaction.response.send_message("❌ Reference points need distinct world X and Y values.", ephemeral=True)
        return
    with Image.open(VENDOR_MAP_PATH) as im:
        width, height = im.size
    if not all(0 <= px < width and 0 <= py < height for px, py in ((px1, py1), (px2, py2))):
        await interaction.response.send_message(f"❌ Pixel points must fit within {width}×{height}.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        def save():
            ws = calibration_sheet()
            ws.clear()
            ws.update(range_name="A1:D3", values=[CALIBRATION_HEADERS,
                [x1, y1, px1, py1], [x2, y2, px2, py2]])
        await asyncio.to_thread(save)
        await notify_vendor_map_update(interaction, "✅ Calibration saved. Check marker alignment against landmarks.")
    except Exception as exc:
        ops.report("vendorcalibrate_cmd", exc)
        await interaction.followup.send(f"❌ Calibration failed: {exc}", ephemeral=True)


async def vendor_image_channel():
    channel = bot.get_channel(cfg.channels['vendor_images'])
    if channel is None:
        channel = await bot.fetch_channel(cfg.channels['vendor_images'])
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != PRIVATE_GUILD_ID:
        raise ValueError("cfg.channels['vendor_images'] must be a text channel in the private server.")
    return channel


@app_commands.command(name="vendor", description="View a vendor's door screenshot and location")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.autocomplete(name=vendor_choices)
async def vendor_cmd(interaction: discord.Interaction, name: str):
    if not await ensure_private_guild(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        vendor = find_vendor(await asyncio.to_thread(vendor_records), name)
        if not vendor:
            await interaction.followup.send("❌ Vendor not found.", ephemeral=True)
            return
        embed = discord.Embed(title=f"📍 {vendor['name']}", color=discord.Color.green())
        embed.add_field(name="Coordinates", value=f"X: `{vendor['x']:g}`  Y: `{vendor['y']:g}`  Z: `{vendor['z']:g}`", inline=False)
        if vendor['door_type']:
            embed.add_field(name="Door Type", value=vendor['door_type'], inline=True)
        if vendor['location']:
            embed.add_field(name="Location / Suburb", value=vendor['location'], inline=True)
        if vendor['description']:
            embed.add_field(name="Notes", value=vendor['description'][:1024], inline=False)
        if not vendor['image_message_id'] or not vendor['image_channel_id']:
            embed.add_field(name="Door Screenshot", value="No screenshot uploaded yet.", inline=False)
            await interaction.followup.send(embed=embed, ephemeral=True)
            return
        channel = bot.get_channel(int(vendor['image_channel_id']))
        if channel is None:
            channel = await bot.fetch_channel(int(vendor['image_channel_id']))
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != PRIVATE_GUILD_ID:
            raise ValueError("Saved image channel is unavailable or not private.")
        message = await channel.fetch_message(int(vendor['image_message_id']))
        if not message.attachments:
            raise ValueError("Saved screenshot message has no attachment.")
        attachment = message.attachments[0]
        image_bytes = await attachment.read()
        filename = attachment.filename
        embed.set_image(url=f"attachment://{filename}")
        await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(image_bytes), filename=filename), ephemeral=True)
    except (discord.NotFound, discord.Forbidden, ValueError) as exc:
        await interaction.followup.send(f"⚠️ Screenshot unavailable: {exc}", ephemeral=True)
    except Exception as exc:
        ops.report("vendor_cmd", exc)
        print(f"Vendor lookup failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send("❌ Could not retrieve vendor details.", ephemeral=True)


async def vendor_filter_choices(interaction: discord.Interaction, current: str, field: str):
    """Autocomplete distinct values actually present in the Vendor Locations sheet."""
    if interaction.guild_id != PRIVATE_GUILD_ID:
        return []
    try:
        records = await asyncio.to_thread(vendor_records)
        unique = {}
        for vendor in records:
            value = vendor[field].strip()
            if value and current.casefold() in value.casefold():
                unique.setdefault(value.casefold(), value)
        return [app_commands.Choice(name=value[:100], value=value[:100])
                for value in sorted(unique.values(), key=str.casefold)[:25]]
    except Exception as exc:
        ops.report("vendor_filter_choices", exc)
        print(f"Vendor filter autocomplete failed: {type(exc).__name__}: {exc}")
        return []


async def vendor_door_type_choices(interaction: discord.Interaction, current: str):
    return await vendor_filter_choices(interaction, current, "door_type")


async def vendor_location_choices(interaction: discord.Interaction, current: str):
    return await vendor_filter_choices(interaction, current, "location")


@app_commands.command(name="vendorrefresh", description="Regenerate the existing vendor map and legend (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
async def vendorrefresh_cmd(interaction: discord.Interaction):
    if not await vendor_leadership(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        result = await publish_vendor_map()
        await interaction.followup.send(result, ephemeral=True)
    except Exception as exc:
        ops.report("vendorrefresh_cmd", exc)
        print(f"Vendor map refresh failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send(f"❌ Could not refresh vendor map: {exc}", ephemeral=True)


@app_commands.command(name="findvendor", description="Find vendors by door type, location, or both")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.describe(door_type="Door type, e.g. Single or Double (optional if location provided)",
                       location="Suburb/location, e.g. Pacific Ocean (optional if door type provided)")
@app_commands.autocomplete(door_type=vendor_door_type_choices, location=vendor_location_choices)
async def findvendor_cmd(interaction: discord.Interaction,
                         door_type: str | None = None, location: str | None = None):
    if not await ensure_private_guild(interaction):
        return
    door_filter = (door_type or "").strip()
    location_filter = (location or "").strip()
    if not door_filter and not location_filter:
        await interaction.response.send_message(
            "❌ Provide **door_type**, **location**, or both to search.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        records = await asyncio.to_thread(vendor_records)
        matches = [v for v in records
                   if (not door_filter or door_filter.casefold() in v["door_type"].casefold())
                   and (not location_filter or location_filter.casefold() in v["location"].casefold())]
        criteria = []
        if door_filter:
            criteria.append(f"Door: {discord.utils.escape_markdown(door_filter)}")
        if location_filter:
            criteria.append(f"Location: {discord.utils.escape_markdown(location_filter)}")
        heading = " · ".join(criteria)
        if not matches:
            await interaction.followup.send(f"🔎 No vendors found for **{heading}**.", ephemeral=True)
            return
        lines = [f"**{discord.utils.escape_markdown(v['name'])}** — "
                 f"{discord.utils.escape_markdown(v['door_type'] or 'Unspecified')} door · "
                 f"{discord.utils.escape_markdown(v['location'] or 'Unknown location')} · "
                 f"`{v['x']:g}, {v['y']:g}, {v['z']:g}`" for v in matches]
        chunks, chunk = [], ""
        for line in lines:
            if len(chunk) + len(line) + 1 > 1800 and chunk:
                chunks.append(chunk)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            chunks.append(chunk)
        for index, body in enumerate(chunks):
            header = f"🔎 **{len(matches)} vendor(s) found** — {heading}\n" if index == 0 else ""
            await interaction.followup.send(header + body, ephemeral=True)
    except Exception as exc:
        ops.report("findvendor_cmd", exc)
        print(f"Find vendor failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send("❌ Could not search vendor locations.", ephemeral=True)


@app_commands.command(name="vendorimage", description="Upload or replace a vendor door screenshot (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.autocomplete(name=vendor_choices)
@app_commands.describe(name="Existing vendor name", image="Screenshot of the vendor entrance")
async def vendorimage_cmd(interaction: discord.Interaction, name: str, image: discord.Attachment):
    if not await vendor_leadership(interaction):
        return
    valid_types = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    if image.content_type not in valid_types or image.size > 8 * 1024 * 1024:
        await interaction.response.send_message("❌ Upload a PNG, JPG, WEBP or GIF no larger than 8 MB.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        vendor = find_vendor(await asyncio.to_thread(vendor_records), name)
        if not vendor:
            await interaction.followup.send("❌ Vendor not found. Use /vendoradd first.", ephemeral=True)
            return
        channel = await vendor_image_channel()
        data = await image.read()
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}[image.content_type]
        filename = f"vendor_door.{extension}"
        new_message = await channel.send(
            content=f"Door screenshot for vendor: {discord.utils.escape_mentions(vendor['name'])}",
            file=discord.File(io.BytesIO(data), filename=filename),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            def save_image_ref():
                current = find_vendor(vendor_records(), name)
                if current is None:
                    raise ValueError("Vendor was removed during upload.")
                vendor_sheet().update(
                    range_name=f"F{current['row']}:G{current['row']}",
                    values=[[str(channel.id), str(new_message.id)]],
                    value_input_option="RAW",
                )
            await asyncio.to_thread(save_image_ref)
        except Exception:
            await new_message.delete()
            raise
        log_action(interaction, "Vendor image", name)
        # Clean up the old image only after the new reference has been saved.
        if vendor['image_message_id'] and vendor['image_channel_id']:
            try:
                old_channel = bot.get_channel(int(vendor['image_channel_id'])) or await bot.fetch_channel(int(vendor['image_channel_id']))
                if isinstance(old_channel, discord.TextChannel) and old_channel.guild.id == PRIVATE_GUILD_ID:
                    old_msg = await old_channel.fetch_message(int(vendor['image_message_id']))
                    if old_msg.author.id == bot.user.id:
                        await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, ValueError):
                pass
        await interaction.followup.send(f"✅ Screenshot saved for **{discord.utils.escape_markdown(vendor['name'])}**. Members can use `/vendor` to view it.", ephemeral=True)
    except Exception as exc:
        ops.report("vendorimage_cmd", exc)
        print(f"Vendor image upload failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send(f"❌ Screenshot upload failed: {exc}", ephemeral=True)


@app_commands.command(name="vendorimageremove", description="Remove a vendor door screenshot (Leadership)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.autocomplete(name=vendor_choices)
async def vendorimageremove_cmd(interaction: discord.Interaction, name: str):
    if not await vendor_leadership(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    try:
        vendor = find_vendor(await asyncio.to_thread(vendor_records), name)
        if not vendor:
            await interaction.followup.send("❌ Vendor not found.", ephemeral=True)
            return
        if not vendor['image_message_id']:
            await interaction.followup.send("ℹ️ No screenshot is saved for this vendor.", ephemeral=True)
            return
        def clear_ref():
            current = find_vendor(vendor_records(), name)
            if not current:
                raise ValueError("Vendor no longer exists.")
            vendor_sheet().update(range_name=f"F{current['row']}:G{current['row']}", values=[["", ""]], value_input_option="RAW")
        await asyncio.to_thread(clear_ref)
        log_action(interaction, "Vendor image removed", name)
        try:
            channel = bot.get_channel(int(vendor['image_channel_id'])) or await bot.fetch_channel(int(vendor['image_channel_id']))
            if isinstance(channel, discord.TextChannel) and channel.guild.id == PRIVATE_GUILD_ID:
                old_msg = await channel.fetch_message(int(vendor['image_message_id']))
                if old_msg.author.id == bot.user.id:
                    await old_msg.delete()
        except (discord.NotFound, discord.Forbidden, ValueError):
            pass
        await interaction.followup.send("✅ Vendor screenshot removed.", ephemeral=True)
    except Exception as exc:
        ops.report("vendorimageremove_cmd", exc)
        await interaction.followup.send(f"❌ Could not remove screenshot: {exc}", ephemeral=True)


@app_commands.command(name="vendormap", description="Show old vendor locations on the custom GTA map")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
async def vendormap_cmd(interaction: discord.Interaction):
    if not await ensure_private_guild(interaction):
        return
    await interaction.response.defer()
    try:
        records = await asyncio.to_thread(vendor_records)
        if not records:
            await interaction.followup.send("No vendors saved yet. Leadership can use /vendoradd.", ephemeral=True)
            return
        output, placed, outside = await asyncio.to_thread(draw_vendor_map, records)
        embeds = build_vendor_embeds(placed, outside, len(records))
        await interaction.followup.send(
            embeds=embeds,
            file=discord.File(output, filename="vendor_locations.png"),
        )
    except FileNotFoundError:
        await interaction.followup.send("❌ Map file missing. Set VENDOR_MAP_PATH to your deployed PNG.", ephemeral=True)
    except ValueError as exc:
        await interaction.followup.send(f"❌ {exc}", ephemeral=True)
    except Exception as exc:
        ops.report("vendormap_cmd", exc)
        print(f"Vendor map failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send(f"❌ Map generation failed: {exc}", ephemeral=True)
