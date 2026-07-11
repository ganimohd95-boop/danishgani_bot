print("BOT STARTING...")
import os, re, hmac, time, hashlib, sqlite3, logging
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
import phonenumbers
from phonenumbers import NumberParseException

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from telegram import (
    Update, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, BotCommand
)
from telegram.constants import ChatType
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

load_dotenv()

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("danishgani_bot")

def required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value

BOT_TOKEN = required("BOT_TOKEN")
PHONE_HASH_KEY = required("PHONE_HASH_KEY")
APP_BASE_URL = os.getenv("APP_BASE_URL", "").rstrip("/")
if not APP_BASE_URL:
    raise RuntimeError("Set APP_BASE_URL, e.g. https://your-service.onrender.com")

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/telegram/webhook")
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH
WEBHOOK_URL = APP_BASE_URL + WEBHOOK_PATH

WEBHOOK_SECRET_TOKEN = os.getenv("WEBHOOK_SECRET_TOKEN", "")
if WEBHOOK_SECRET_TOKEN and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET_TOKEN):
    raise RuntimeError("WEBHOOK_SECRET_TOKEN must be 1-256 chars: A-Z a-z 0-9 _ -")

DB_PATH = os.getenv("DB_PATH", "/var/data/bot.sqlite3")
DEFAULT_REGION = os.getenv("DEFAULT_REGION", "IN").upper()
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "10000"))
DROP_PENDING_UPDATES = os.getenv("DROP_PENDING_UPDATES", "true").lower() in {"1", "true", "yes"}

LOOKUP_LIMIT_PER_MIN = int(os.getenv("LOOKUP_LIMIT_PER_MIN", "10"))
lookup_hits: dict[int, list[float]] = {}

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def db_conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn

def init_db():
    with db_conn() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id INTEGER PRIMARY KEY,
            phone_hash TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            username TEXT,
            registered_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_users_phone_hash ON users(phone_hash);")

def normalize_phone(raw: str) -> str:
    cleaned = re.sub(r"[^\d+]", "", raw.strip())
    candidates = []
    if cleaned.startswith("+"):
        candidates.append((cleaned, None))
    else:
        candidates.append((cleaned, DEFAULT_REGION))
        digits = re.sub(r"\D", "", cleaned)
        if digits:
            candidates.append(("+" + digits, None))

    for value, region in candidates:
        try:
            n = phonenumbers.parse(value, region)
            if phonenumbers.is_possible_number(n) and phonenumbers.is_valid_number(n):
                return phonenumbers.format_number(n, phonenumbers.PhoneNumberFormat.E164)
        except NumberParseException:
            continue
    raise ValueError("Invalid phone number. Use international format, e.g. +919876543210.")

def phone_hash(e164: str) -> str:
    return hmac.new(PHONE_HASH_KEY.encode(), e164.encode(), hashlib.sha256).hexdigest()

def display_name(user) -> str:
    name = (user.full_name or user.first_name or "Telegram user").strip()
    return name[:80]

def get_user_by_id(telegram_id: int):
    with db_conn() as con:
        return con.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()

def get_user_by_hash(phash: str):
    with db_conn() as con:
        return con.execute("SELECT * FROM users WHERE phone_hash=?", (phash,)).fetchone()

def register_user(telegram_id: int, phash: str, name: str, username: str | None) -> tuple[bool, str]:
    now = utc_now()
    with db_conn() as con:
        existing = con.execute("SELECT telegram_id FROM users WHERE phone_hash=?", (phash,)).fetchone()
        if existing and int(existing["telegram_id"]) != int(telegram_id):
            return False, "This phone is already registered by another opt-in Telegram user."
        con.execute("""
        INSERT INTO users (telegram_id, phone_hash, display_name, username, registered_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            phone_hash=excluded.phone_hash,
            display_name=excluded.display_name,
            username=excluded.username,
            updated_at=excluded.updated_at;
        """, (telegram_id, phash, name, username, now, now))
    return True, "registered"

def delete_user(telegram_id: int) -> bool:
    with db_conn() as con:
        cur = con.execute("DELETE FROM users WHERE telegram_id=?", (telegram_id,))
        return cur.rowcount > 0

def rate_limited(user_id: int) -> bool:
    now = time.time()
    window = [t for t in lookup_hits.get(user_id, []) if now - t < 60]
    if len(window) >= LOOKUP_LIMIT_PER_MIN:
        lookup_hits[user_id] = window
        return True
    window.append(now)
    lookup_hits[user_id] = window
    return False

def contact_keyboard():
    return ReplyKeyboardMarkup(
        [[KeyboardButton("Share my phone securely", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Tap the button to register"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Welcome to the opt-in phone lookup bot.\n\n"
        "To register, tap the secure Telegram contact button below. "
        "Forwarded/manual contacts are rejected. Raw phone numbers are not stored.",
        reply_markup=contact_keyboard()
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Commands:\n"
        "/register - share your own Telegram contact and opt in\n"
        "/lookup <phone> - registered users can check an opt-in phone\n"
        "/whoami - view registration status\n"
        "/delete - delete your registration\n"
        "/privacy - privacy summary\n"
        "/help - commands"
    )

async def register_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Tap the button below. Only your own Telegram contact will be accepted.",
        reply_markup=contact_keyboard()
    )

async def privacy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Privacy summary:\n"
        "- Registration requires your own Telegram contact.\n"
        "- The bot checks contact.user_id equals your Telegram user id.\n"
        "- Phone numbers are normalized, HMAC-hashed, then discarded.\n"
        "- Lookups are restricted to registered users.\n"
        "- /delete removes your registration.\n"
        "- Do not use this for non-consensual identification."
    )

async def require_registered(update: Update):
    row = get_user_by_id(update.effective_user.id)
    if not row:
        await update.message.reply_text("Please register first with /register.")
        return None
    return row

async def contact_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user

    if update.effective_chat.type != ChatType.PRIVATE:
        await msg.reply_text("Please register in a private chat with the bot.")
        return

    c = msg.contact
    if not c or not c.user_id or int(c.user_id) != int(user.id):
        await msg.reply_text(
            "Rejected. You must tap the bot’s contact button and share your own Telegram contact.",
            reply_markup=contact_keyboard()
        )
        return

    try:
        e164 = normalize_phone(c.phone_number)
    except ValueError as exc:
        await msg.reply_text(str(exc))
        return

    ok, detail = register_user(user.id, phone_hash(e164), display_name(user), user.username)
    if not ok:
        await msg.reply_text(detail)
        return

    await msg.reply_text(
        "Registered ✅\n\n"
        "Your raw phone number was not stored. You can now use /lookup <phone>.",
        reply_markup=ReplyKeyboardRemove()
    )

async def lookup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    row = await require_registered(update)
    if not row:
        return

    if rate_limited(update.effective_user.id):
        await update.message.reply_text("Too many lookups. Please try again later.")
        return

    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Usage: /lookup +919876543210")
        return

    try:
        e164 = normalize_phone(raw)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    target = get_user_by_hash(phone_hash(e164))
    if not target:
        await update.message.reply_text("No registered opt-in user found for that number.")
        return

    if int(target["telegram_id"]) == int(update.effective_user.id):
        await update.message.reply_text("Match found ✅ This is your registered number.")
        return

    username = target["username"]
    public_identity = f"@{username}" if username else f"{target['display_name']} (no public username)"
    await update.message.reply_text(
        "Match found ✅\n"
        f"Opt-in Telegram user: {public_identity}\n\n"
        "Raw phone numbers are not stored or shown."
    )

async def whoami_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    row = get_user_by_id(update.effective_user.id)
    if not row:
        await update.message.reply_text("You are not registered. Use /register.")
        return
    await update.message.reply_text(
        "You are registered ✅\n"
        f"Display name: {row['display_name']}\n"
        f"Username: @{row['username']}" if row["username"] else
        "You are registered ✅\nNo public username on record."
    )

async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    removed = delete_user(update.effective_user.id)
    if removed:
        await update.message.reply_text(
            "Deleted ✅ Your registration and phone hash were removed.",
            reply_markup=ReplyKeyboardRemove()
        )
    else:
        await update.message.reply_text("No registration found.")

async def fallback_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if get_user_by_id(update.effective_user.id):
        await update.message.reply_text("Use /lookup <phone>, /whoami, /delete, or /help.")
    else:
        await update.message.reply_text("Please register first with /register.")

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Handler error", exc_info=context.error)

application = Application.builder().token(BOT_TOKEN).updater(None).build()
application.add_handler(CommandHandler("start", start))
application.add_handler(CommandHandler("help", help_cmd))
application.add_handler(CommandHandler("register", register_cmd))
application.add_handler(CommandHandler("privacy", privacy_cmd))
application.add_handler(CommandHandler("lookup", lookup_cmd))
application.add_handler(CommandHandler("whoami", whoami_cmd))
application.add_handler(CommandHandler("delete", delete_cmd))
application.add_handler(MessageHandler(filters.CONTACT, contact_handler))
application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, fallback_text))
application.add_error_handler(error_handler)

async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET_TOKEN:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        if not hmac.compare_digest(got or "", WEBHOOK_SECRET_TOKEN):
            return PlainTextResponse("forbidden", status_code=403)

    try:
        data = await request.json()
    except Exception:
        return PlainTextResponse("bad json", status_code=400)

    await application.update_queue.put(Update.de_json(data, application.bot))
    return Response(status_code=200)

async def healthz(request: Request):
    try:
        with db_conn() as con:
            con.execute("SELECT 1").fetchone()
        return JSONResponse({"ok": True, "db": "ok"})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

async def main():
    init_db()
    starlette_app = Starlette(routes=[
        Route(WEBHOOK_PATH, telegram_webhook, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
    ])

    config = uvicorn.Config(starlette_app, host=HOST, port=PORT, log_level="info")
    server = uvicorn.Server(config)

    async with application:
        await application.start()
        await application.bot.set_my_commands([
            BotCommand("register", "Opt in with your own Telegram contact"),
            BotCommand("lookup", "Look up an opt-in phone number"),
            BotCommand("whoami", "Show registration status"),
            BotCommand("delete", "Delete your registration"),
            BotCommand("privacy", "Privacy summary"),
            BotCommand("help", "Show commands"),
        ])
        await application.bot.set_webhook(
            url=WEBHOOK_URL,
            allowed_updates=["message"],
            secret_token=WEBHOOK_SECRET_TOKEN or None,
            drop_pending_updates=DROP_PENDING_UPDATES,
        )
        log.info("Webhook configured: %s", WEBHOOK_URL)
        await server.serve()
        await application.stop()

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
