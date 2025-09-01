import asyncio
import csv
import io
import os
from dataclasses import dataclass
from typing import Optional, Tuple

import aiosqlite
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)

# ────────────────────────── config ──────────────────────────
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or ":" not in BOT_TOKEN:
    raise ValueError("BOT_TOKEN missing or malformed. Put it in .env as BOT_TOKEN=123:AA...")

ADMIN_IDS = {
    i.strip()
    for i in (os.getenv("ADMINS", "")).split(",")
    if i.strip().isdigit()
}

DB_PATH = "sneakers.db"

# ────────────────────────── model ──────────────────────────
CREATE_SQL = """
CREATE TABLE IF NOT EXISTS inventory (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sku TEXT NOT NULL,
  model TEXT NOT NULL,
  size TEXT NOT NULL,
  colorway TEXT DEFAULT '',
  price INTEGER DEFAULT 0,           -- store cents (e.g., 19900 = $199.00)
  qty INTEGER NOT NULL DEFAULT 0,
  UNIQUE(sku, size)
);
CREATE INDEX IF NOT EXISTS idx_inventory_sku ON inventory(sku);
"""

@dataclass
class Item:
    sku: str
    model: str
    size: str
    colorway: str
    price: int
    qty: int

# ────────────────────────── utils ──────────────────────────
def cents_to_text(v: int) -> str:
    # display as USD by default; change if you need KHR
    return f"${v/100:.2f}"

def is_admin(update: Update) -> bool:
    if not ADMIN_IDS:
        return True  # if no admins configured, allow everyone
    uid = str(update.effective_user.id) if update.effective_user else ""
    return uid in ADMIN_IDS

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_SQL)
        await db.commit()

async def upsert_item(item: Item):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO inventory (sku, model, size, colorway, price, qty)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(sku, size) DO UPDATE SET
              model=excluded.model,
              colorway=excluded.colorway,
              price=excluded.price,
              qty=inventory.qty + excluded.qty
            """,
            (item.sku, item.model, item.size, item.colorway, item.price, item.qty)
        )
        await db.commit()

async def adjust_stock(sku: str, size: str, delta: int) -> Tuple[bool, str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT qty FROM inventory WHERE sku=? AND size=?", (sku, size))
        row = await cur.fetchone()
        if not row:
            return False, "Item not found."
        new_qty = row[0] + delta
        if new_qty < 0:
            return False, f"Insufficient stock. Current qty: {row[0]}"
        await db.execute("UPDATE inventory SET qty=? WHERE sku=? AND size=?", (new_qty, sku, size))
        await db.commit()
        return True, f"New qty for {sku} / {size}: {new_qty}"

# ────────────────────────── command handlers ──────────────────────────
HELP_TEXT = (
    "*Sneaker Inventory Bot*\n"
    "Commands:\n"
    "• /add `<SKU>` | `<Model>` | `<Size>` | `<Qty>` | `<Price>` | `<Colorway>`\n"
    "• /sell `<SKU>` | `<Size>` | `<Qty>`\n"
    "• /stock `<SKU or text>` — search items\n"
    "• /list — list all (first 50)\n"
    "• /lowstock `[threshold]` — default 3\n"
    "• /setprice `<SKU>` | `<Size>` | `<Price>`\n"
    "• /import — send a CSV file after this command\n"
    "• /export — get CSV of current inventory\n"
    "• /help — show this"
)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("hello 👟\n" + HELP_TEXT, parse_mode=ParseMode.MARKDOWN)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN)

def parse_fields(text: str, expected: int) -> Optional[list]:
    # split by | and strip; expected = number of fields needed
    parts = [p.strip() for p in text.split("|")]
    return parts if len(parts) >= expected else None

async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await update.message.reply_text("You are not allowed to use /add.")
    if not update.message or not update.message.text:
        return
    # format: /add SKU | Model | Size | Qty | Price | Colorway
    body = update.message.text.partition(" ")[2].strip()
    fields = parse_fields(body, 4)
    if not fields:
        return await update.message.reply_text("Usage:\n/add SKU | Model | Size | Qty | [Price] | [Colorway]")
    sku, model, size, qty = fields[:4]
    price = 0
    colorway = fields[5] if len(fields) >= 6 else (fields[4] if len(fields) >=5 and fields[4].isalpha() else "")
    # if 5th looks like number, treat it as price
    if len(fields) >=5 and fields[4].replace(".","",1).isdigit():
        price = int(round(float(fields[4]) * 100))
    try:
        qty = int(qty)
    except:
        return await update.message.reply_text("Qty must be an integer.")
    await upsert_item(Item(sku=sku, model=model, size=size, colorway=colorway, price=price, qty=qty))
    await update.message.reply_text(f"Added/updated: {sku} | {model} | {size} | +{qty} | {cents_to_text(price)} | {colorway}")

async def sell_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await update.message.reply_text("You are not allowed to use /sell.")
    # /sell SKU | Size | Qty
    body = update.message.text.partition(" ")[2].strip()
    fields = parse_fields(body, 3)
    if not fields:
        return await update.message.reply_text("Usage:\n/sell SKU | Size | Qty")
    sku, size, qty = fields[:3]
    try:
        qty = int(qty)
    except:
        return await update.message.reply_text("Qty must be an integer.")
    ok, msg = await adjust_stock(sku, size, -qty)
    await update.message.reply_text(("✅ " if ok else "❌ ") + msg)

async def setprice_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await update.message.reply_text("You are not allowed to use /setprice.")
    # /setprice SKU | Size | Price
    body = update.message.text.partition(" ")[2].strip()
    fields = parse_fields(body, 3)
    if not fields:
        return await update.message.reply_text("Usage:\n/setprice SKU | Size | Price")
    sku, size, price_str = fields[:3]
    try:
        price = int(round(float(price_str) * 100))
    except:
        return await update.message.reply_text("Price must be a number, e.g., 199.99")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("UPDATE inventory SET price=? WHERE sku=? AND size=?", (price, sku, size))
        await db.commit()
        if cur.rowcount == 0:
            return await update.message.reply_text("Item not found.")
    await update.message.reply_text(f"Updated price for {sku}/{size} → {cents_to_text(price)}")

async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT sku, model, size, colorway, price, qty FROM inventory ORDER BY model LIMIT 50")
        rows = await cur.fetchall()
    if not rows:
        return await update.message.reply_text("Inventory is empty.")
    lines = []
    for sku, model, size, color, price, qty in rows:
        lines.append(f"{sku} | {model} | {size} | {color} | {cents_to_text(price)} | qty:{qty}")
    await update.message.reply_text("• " + "\n• ".join(lines))

async def stock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.message.text.partition(" ")[2].strip()
    if not q:
        return await update.message.reply_text("Usage:\n/stock `<SKU or keyword>`")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            SELECT sku, model, size, colorway, price, qty
            FROM inventory
            WHERE sku LIKE ? OR model LIKE ? OR colorway LIKE ?
            ORDER BY model LIMIT 50
            """,
            (f"%{q}%", f"%{q}%", f"%{q}%")
        )
        rows = await cur.fetchall()
    if not rows:
        return await update.message.reply_text("No matches.")
    lines = [f"{r[0]} | {r[1]} | {r[2]} | {r[3]} | {cents_to_text(r[4])} | qty:{r[5]}" for r in rows]
    await update.message.reply_text("• " + "\n• ".join(lines))

async def lowstock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        threshold = int(update.message.text.split(maxsplit=1)[1])
    except:
        threshold = 3
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT sku, model, size, qty FROM inventory WHERE qty <= ? ORDER BY qty ASC",
            (threshold,)
        )
        rows = await cur.fetchall()
    if not rows:
        return await update.message.reply_text(f"No items at or below {threshold}.")
    lines = [f"{sku} | {model} | {size} | qty:{qty}" for sku, model, size, qty in rows]
    await update.message.reply_text("Low stock:\n• " + "\n• ".join(lines))

# ── import/export CSV ───────────────────────────────────────
IMPORT_HELP = (
    "Send a CSV file with headers: sku,model,size,colorway,price,qty\n"
    "• price in dollars (e.g., 199.99) or leave blank\n"
    "• qty integer\n"
)

async def import_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return await update.message.reply_text("You are not allowed to use /import.")
    await update.message.reply_text("Okay, send the CSV file now.\n" + IMPORT_HELP)

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.document:
        return
    if not is_admin(update):
        return await update.message.reply_text("You are not allowed to import.")
    file = await update.message.document.get_file()
    bio = await file.download_as_bytearray()
    text = bio.decode("utf-8", errors="ignore")
    rd = csv.DictReader(io.StringIO(text))
    count = 0
    async with aiosqlite.connect(DB_PATH) as db:
        for row in rd:
            sku = row.get("sku","").strip()
            model = row.get("model","").strip()
            size = row.get("size","").strip()
            color = row.get("colorway","").strip()
            price_str = (row.get("price","") or "").strip()
            qty_str = (row.get("qty","0") or "0").strip()
            if not (sku and model and size):
                continue
            price = 0
            if price_str:
                try:
                    price = int(round(float(price_str)*100))
                except:
                    price = 0
            try:
                qty = int(qty_str)
            except:
                qty = 0
            await db.execute(
                """
                INSERT INTO inventory (sku, model, size, colorway, price, qty)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku, size) DO UPDATE SET
                  model=excluded.model,
                  colorway=excluded.colorway,
                  price=excluded.price,
                  qty=inventory.qty + excluded.qty
                """,
                (sku, model, size, color, price, qty)
            )
            count += 1
        await db.commit()
    await update.message.reply_text(f"Imported {count} rows ✅")

async def export_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # build CSV in-memory
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT sku, model, size, colorway, price, qty FROM inventory ORDER BY model")
        rows = await cur.fetchall()
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(["sku","model","size","colorway","price","qty"])
    for sku, model, size, color, price, qty in rows:
        wr.writerow([sku, model, size, color, f"{price/100:.2f}", qty])
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    await update.message.reply_document(document=data, filename="inventory_export.csv", caption="Here you go!")

# ────────────────────────── main ────────────────────────────
async def on_startup(app: Application):
    await init_db()
    print("DB ready.")

def main():
    app = ApplicationBuilder().token(BOT_TOKEN).concurrent_updates(True).build()

    # handlers...
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("sell", sell_cmd))
    app.add_handler(CommandHandler("setprice", setprice_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("stock", stock_cmd))
    app.add_handler(CommandHandler("lowstock", lowstock_cmd))
    app.add_handler(CommandHandler("import", import_cmd))
    app.add_handler(CommandHandler("export", export_cmd))

    # CSV uploads
    csv_filter = filters.Document.FileExtension("csv") | filters.Document.MimeType("text/csv")
    app.add_handler(MessageHandler(csv_filter, handle_document))

    # prepare DB
    app.post_init = on_startup

    # ── run: polling (default) or webhook (for 24/7 hosting) ──
    import os
    mode = os.getenv("MODE", "polling").lower()
    if mode == "webhook":
        port = int(os.getenv("PORT", 8080))   # host will inject PORT
        base = os.getenv("BASE_URL")          # your public URL, no trailing slash
        if not base:
            raise ValueError("BASE_URL required in webhook mode")

        path = BOT_TOKEN.replace(":", "_")    # unique path
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path=path,
            webhook_url=f"{base}/{path}",
        )
    else:
        app.run_polling(allowed_updates=["message", "callback_query"])
