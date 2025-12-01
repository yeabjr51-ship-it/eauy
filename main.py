import logging
import asyncio
import random
import html
import time
import os
from datetime import datetime

import aiosqlite
from aiogram import Bot, Dispatcher, types
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

from aiohttp import web

# ---------------- CONFIG ----------------
API_TOKEN = os.getenv("API_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))  # Must be numeric
WEBHOOK_HOST = os.getenv("WEBHOOK_URL")   # Example: https://yourapp.onrender.com
WEBHOOK_PATH = "/webhook"
WEBHOOK_URL = WEBHOOK_HOST + WEBHOOK_PATH

APP_HOST = "0.0.0.0"
APP_PORT = int(os.getenv("PORT", 10000))

CONFESSION_NAME = "EAU Confession"
CONFESSION_COOLDOWN = 30
COMMENT_COOLDOWN = 10

BAD_WORDS = {"badword1", "badword2"}
AVATAR_EMOJIS = ["🗿","👤","👽","🤖","👻","🦊","🐼","🐵","🐥","🦄","😺","😎","🫥","🪄","🧋"]

DB_PATH = "eaubot.db"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=API_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

BOT_USERNAME = None
_last_confession = {}
_last_comment = {}

# ---------------- FSM ----------------
class AddCommentState(StatesGroup):
    waiting_for_comment = State()

# ---------------- HELPERS ----------------
def check_profanity(text):
    t = text.lower()
    return any(w in t for w in BAD_WORDS)

def format_confession_message(conf_id: int, text: str) -> str:
    t = html.escape(text)
    return f"👀 <b>{CONFESSION_NAME} #{conf_id}</b>\n\n{t}\n\n#Other"

def build_channel_keyboard(conf_id: int, comment_count: int, bot_username: str):
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton(f"👀 Browse Comments ({comment_count})", url=f"https://t.me/{bot_username}?start=view_{conf_id}"),
        InlineKeyboardButton("➕ Add Comment", url=f"https://t.me/{bot_username}?start=add_{conf_id}")
    )
    return kb

def build_comment_page_keyboard(conf_id: int, page: int, total_pages: int):
    kb = InlineKeyboardMarkup(row_width=2)
    if page > 1:
        kb.add(InlineKeyboardButton("⬅️ Prev", callback_data=f"page:{conf_id}:{page-1}"))
    if page < total_pages:
        kb.add(InlineKeyboardButton("Next ➡️", callback_data=f"page:{conf_id}:{page+1}"))
    kb.add(InlineKeyboardButton("➕ Add Comment", url=f"https://t.me/{BOT_USERNAME}?start=add_{conf_id}"))
    return kb

def get_top_menu():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("📝 Confess")
    kb.add("👀 Browse Confessions")
    return kb

# ---------------- DATABASE ----------------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS confessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            channel_message_id INTEGER,
            author_id INTEGER
        )
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            confession_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            avatar TEXT,
            timestamp INTEGER NOT NULL
        )
        """)
        await db.commit()

async def db_execute(query, params=(), fetch=False):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, params)
        if fetch:
            rows = await cursor.fetchall()
            await db.commit()
            return rows
        await db.commit()

# ---------------- HANDLERS ----------------
@dp.message(commands=["start"])
async def cmd_start(message: types.Message, state: FSMContext):
    await message.answer("Welcome to EAU Ventz 😊", reply_markup=get_top_menu())
    args = message.get_args()
    if args:
        if args.startswith("view_"):
            conf_id = int(args.split("_")[1])
            await send_comments_page(message.chat.id, conf_id, 1)
            return
        if args.startswith("add_"):
            conf_id = int(args.split("_")[1])
            await message.answer("Send your comment:")
            await state.update_data(confession_id=conf_id)
            await state.set_state(AddCommentState.waiting_for_comment)
            return

@dp.message(lambda m: m.text in ["📝 Confess", "👀 Browse Confessions"])
async def menu_buttons(message: types.Message):
    if message.text == "📝 Confess":
        await message.answer("Send your confession 😊.")
    else:
        await message.answer("Browse confessions here:\nhttps://t.me/eauvents")

@dp.message()
async def receive_confession(message: types.Message, state: FSMContext):
    if message.chat.type != "private" or await state.get_state() is not None:
        return

    uid = message.from_user.id
    now = time.time()
    if now - _last_confession.get(uid, 0) < CONFESSION_COOLDOWN:
        return await message.reply(f"Cooldown active. Wait {CONFESSION_COOLDOWN}s.")

    text = message.text.strip()
    if check_profanity(text):
        return await message.reply("Your confession contains banned words.")

    ts = int(now)
    try:
        await db_execute(
            "INSERT INTO confessions (text, timestamp, author_id) VALUES (?, ?, ?)",
            (text, ts, uid)
        )
        conf_id = (await db_execute(
            "SELECT id FROM confessions ORDER BY id DESC LIMIT 1",
            fetch=True
        ))[0][0]

        formatted = format_confession_message(conf_id, text)
        sent = await bot.send_message(
            CHANNEL_ID,
            formatted,
            parse_mode=ParseMode.HTML,
            reply_markup=build_channel_keyboard(conf_id, 0, BOT_USERNAME)
        )
        await db_execute(
            "UPDATE confessions SET channel_message_id=? WHERE id=?",
            (sent.message_id, conf_id)
        )
        _last_confession[uid] = now
        await message.reply(f"Posted as #{conf_id}")
    except Exception as e:
        logger.error(f"Error posting confession: {e}")
        await message.reply("Failed to post confession. Please try later.")

@dp.message(AddCommentState.waiting_for_comment)
async def process_comment(message: types.Message, state: FSMContext):
    uid = message.from_user.id
    now = time.time()
    if now - _last_comment.get(uid, 0) < COMMENT_COOLDOWN:
        return await message.reply(f"Cooldown active. Wait {COMMENT_COOLDOWN}s.")

    text = message.text.strip()
    if not text:
        await message.reply("Empty comment.")
        return await state.clear()
    if check_profanity(text):
        await message.reply("Contains banned words.")
        return await state.clear()

    data = await state.get_data()
    confession_id = data["confession_id"]
    avatar = random.choice(AVATAR_EMOJIS)
    ts = int(now)

    try:
        await db_execute(
            "INSERT INTO comments (confession_id, text, avatar, timestamp) VALUES (?, ?, ?, ?)",
            (confession_id, text, avatar, ts)
        )
        rows = await db_execute(
            "SELECT channel_message_id FROM confessions WHERE id=?",
            (confession_id,),
            fetch=True
        )
        if rows and rows[0][0]:
            ch_msg = rows[0][0]
            cnt = (await db_execute(
                "SELECT COUNT(*) FROM comments WHERE confession_id=?",
                (confession_id,),
                fetch=True
            ))[0][0]
            await bot.edit_message_reply_markup(
                CHANNEL_ID,
                ch_msg,
                reply_markup=build_channel_keyboard(confession_id, cnt, BOT_USERNAME)
            )
        _last_comment[uid] = now
        await message.reply("Comment added!")
    except Exception as e:
        logger.error(f"Error adding comment: {e}")
        await message.reply("Failed to add comment. Please try later.")
    finally:
        await state.clear()

# ---------------- COMMENTS VIEW ----------------
async def send_comments_page(chat_id, confession_id, page):
    PAGE = 4
    conf = await db_execute(
        "SELECT text FROM confessions WHERE id=?",
        (confession_id,), fetch=True
    )
    if not conf:
        return await bot.send_message(chat_id, "Not found.")

    conf_text = conf[0][0]
    total = (await db_execute(
        "SELECT COUNT(*) FROM comments WHERE confession_id=?",
        (confession_id,), fetch=True
    ))[0][0]
    total_pages = max(1, (total + PAGE - 1) // PAGE)
    offset = (page - 1) * PAGE
    rows = await db_execute(
        "SELECT id, text, avatar FROM comments WHERE confession_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
        (confession_id, PAGE, offset),
        fetch=True
    )

    body = f"👀 <b>{CONFESSION_NAME} #{confession_id}</b>\n\n{html.escape(conf_text)}\n\n"
    body += f"💬 Comments page {page}/{total_pages}:\n\n"
    for cid, ctext, avatar in rows:
        body += f"{avatar} <b>#{cid}</b>\n{html.escape(ctext)}\n\n"

    kb = build_comment_page_keyboard(confession_id, page, total_pages)
    await bot.send_message(chat_id, body, parse_mode=ParseMode.HTML, reply_markup=kb)

# ---------------- CALLBACK ----------------
@dp.callback_query(lambda c: c.data.startswith("page:"))
async def callback_page(call: types.CallbackQuery):
    await call.answer()
    _, conf, pg = call.data.split(":")
    await send_comments_page(call.from_user.id, int(conf), int(pg))

# ---------------- WEBHOOK ----------------
async def on_startup(app):
    await bot.delete_webhook()
    await bot.set_webhook(WEBHOOK_URL)
    await init_db()
    me = await bot.get_me()
    global BOT_USERNAME
    BOT_USERNAME = me.username
    logger.info("Webhook set successfully")

async def handle_webhook(request):
    data = await request.json()
    update = types.Update(**data)
    await dp.process_update(update)
    return web.Response(text="OK")

def start():
    app = web.Application()
    app.router.add_post(WEBHOOK_PATH, handle_webhook)
    app.on_startup.append(on_startup)
    return app

if __name__ == "__main__":
    web.run_app(start(), host=APP_HOST, port=APP_PORT)
