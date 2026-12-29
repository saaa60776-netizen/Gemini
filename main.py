import asyncio
import io
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager, suppress

import uvicorn
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from dotenv import load_dotenv
from fastapi import FastAPI
from google import genai
from google.genai import types

load_dotenv()
logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip()
}

ADMIN_USERNAME = os.getenv(
    "ADMIN_USERNAME", "nhorsokea"
).lstrip("@")

DB_PATH = os.getenv("DB_PATH", "stats.db")

if not BOT_TOKEN or not GEMINI_API_KEY or not ADMIN_IDS:
    raise RuntimeError(
        "Please set BOT_TOKEN, GEMINI_API_KEY and ADMIN_IDS"
    )

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
client = genai.Client(api_key=GEMINI_API_KEY)

CREATOR = (
    f"\n\n👤 *អ្នកបង្កើត:* "
    f"[@{ADMIN_USERNAME}](https://t.me/{ADMIN_USERNAME})"
)

SYSTEM_PROMPT = """
You are a careful tutor.
Answer in the user's language, defaulting to Khmer.
For mathematics, show concise steps and a clear final answer.
Check your arithmetic. If unsure, clearly say so.
For images, read the question first, then answer or solve it.
Use only simple Telegram legacy Markdown:
*bold*, _italic_, and backticks for inline/code blocks.
Do not use HTML, tables, MarkdownV2 escapes, or add a creator signature.
Keep answers below 3000 characters when possible.
"""


# ---------- SQLite: users និង stats ----------

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS counters (
                name TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            )
        """)


def save_user(user):
    with db() as conn:
        conn.execute("""
            INSERT INTO users(user_id, username, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
        """, (user.id, user.username, user.full_name))


def bump(name):
    with db() as conn:
        conn.execute("""
            INSERT INTO counters(name, value) VALUES (?, 1)
            ON CONFLICT(name) DO UPDATE SET
                value = counters.value + 1
        """, (name,))


def track_request(message: Message, kind: str):
    if message.from_user:
        save_user(message.from_user)

    bump("messages")
    bump(kind)


def get_stats():
    with db() as conn:
        users = conn.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        counters = dict(
            conn.execute(
                "SELECT name, value FROM counters"
            ).fetchall()
        )

    return users, counters


def get_user_ids():
    with db() as conn:
        rows = conn.execute(
            "SELECT user_id FROM users"
        ).fetchall()

    return [row[0] for row in rows]


# ---------- Markdown និង Gemini ----------

async def send_markdown(chat_id: int, text: str):
    """
    ផ្ញើ Telegram Markdown និងបន្ថែម creator signature។
    បើ Telegram reject Markdown នឹងផ្ញើជា plain text វិញ។
    """
    text = (text or "គ្មានចម្លើយ") + CREATOR

    # Telegram កំណត់ប្រហែល 4096 តួអក្សរ/សារ
    for index in range(0, len(text), 3500):
        part = text[index:index + 3500]

        try:
            await bot.send_message(
                chat_id,
                part,
                parse_mode="Markdown"
            )
        except TelegramBadRequest:
            await bot.send_message(chat_id, part)


def generate_answer(
    prompt: str,
    image_bytes=None,
    mime_type: str = "image/jpeg"
):
    contents = [prompt]

    if image_bytes:
        contents.insert(
            0,
            types.Part.from_bytes(
                data=image_bytes,
                mime_type=mime_type
            )
        )

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.2,
        ),
    )

    return response.text or "Gemini មិនបានត្រឡប់ចម្លើយមកទេ។"


def is_admin(message: Message) -> bool:
    return bool(
        message.from_user
        and message.from_user.id in ADMIN_IDS
    )


# ---------- Commands ----------

@dp.message(CommandStart())
async def start_command(message: Message):
    if message.from_user:
        save_user(message.from_user)

    await send_markdown(
        message.chat.id,
        "សួស្តី! 👋\n\n"
        "• ផ្ញើ *អក្សរ* ដើម្បីសួរសំណួរ ឬគណនាលំហាត់\n"
        "• ផ្ញើ *រូបភាព* ហើយអាចសរសេរ caption បន្ថែម\n\n"
        "ឧទាហរណ៍ caption: "
        "`សូមដោះស្រាយលំហាត់នេះជាជំហានៗ`"
    )


@dp.message(Command("stats"))
async def stats_command(message: Message):
    if not is_admin(message):
        return await send_markdown(
            message.chat.id,
            "⛔ Command នេះសម្រាប់ admin ប៉ុណ្ណោះ។"
        )

    users, counters = get_stats()

    await send_markdown(
        message.chat.id,
        "📊 *Bot Stats*\n"
        f"• Users: `{users}`\n"
        f"• Requests: `{counters.get('messages', 0)}`\n"
        f"• Text: `{counters.get('text', 0)}`\n"
        f"• Images: `{counters.get('images', 0)}`"
    )


@dp.message(Command("broadcast"))
async def broadcast_command(message: Message):
    if not is_admin(message):
        return await send_markdown(
            message.chat.id,
            "⛔ Command នេះសម្រាប់ admin ប៉ុណ្ណោះ។"
        )

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) != 2 or not parts[1].strip():
        return await send_markdown(
            message.chat.id,
            "របៀបប្រើ: `/broadcast YOUR_MESSAGE`"
        )

    text = parts[1].strip()

    if len(text) > 3000:
        return await send_markdown(
            message.chat.id,
            "⛔ Broadcast អតិបរមា 3000 តួអក្សរ។"
        )

    user_ids = get_user_ids()

    await message.answer(
        f"កំពុង broadcast ទៅ {len(user_ids)} users..."
    )

    success = 0
    failed = 0

    for user_id in user_ids:
        try:
            await send_markdown(user_id, text)
            success += 1
        except Exception as error:
            failed += 1
            logging.warning(
                "Broadcast to %s failed: %s",
                user_id,
                error
            )

        # កាត់បន្ថយហានិភ័យ Telegram flood limit
        await asyncio.sleep(0.1)

    await send_markdown(
        message.chat.id,
        "✅ *Broadcast រួចរាល់*\n"
        f"Success: `{success}`\n"
        f"Failed: `{failed}`"
    )


# ---------- Text questions ----------

@dp.message(F.text & ~F.text.startswith("/"))
async def text_handler(message: Message):
    track_request(message, "text")

    status = await message.answer("⏳ កំពុងគិត...")

    try:
        answer = await asyncio.to_thread(
            generate_answer,
            message.text or ""
        )
    except Exception:
        logging.exception("Gemini text request failed")

        with suppress(Exception):
            await status.edit_text(
                "❌ មានបញ្ហាពេលតភ្ជាប់ Gemini។ "
                "សូមពិនិត្យ API key/model ឬព្យាយាមម្តងទៀត។"
            )
        return

    with suppress(Exception):
        await status.delete()

    await send_markdown(message.chat.id, answer)


# ---------- Image questions ----------

@dp.message(F.photo)
async def photo_handler(message: Message):
    track_request(message, "images")

    status = await message.answer(
        "⏳ កំពុងវិភាគរូបភាព..."
    )

    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)

        if not file.file_path:
            raise ValueError("Telegram returned empty file_path")

        buffer = io.BytesIO()
        await bot.download_file(file.file_path, buffer)

        prompt = message.caption or (
            "សូមអានរូបភាពនេះ ហើយឆ្លើយសំណួរ "
            "ឬដោះស្រាយលំហាត់ដែលមានក្នុងរូបជាជំហានៗ។"
        )

        mime_type = (
            "image/png"
            if file.file_path.lower().endswith(".png")
            else "image/jpeg"
        )

        answer = await asyncio.to_thread(
            generate_answer,
            prompt,
            buffer.getvalue(),
            mime_type
        )

    except Exception:
        logging.exception("Gemini image request failed")

        with suppress(Exception):
            await status.edit_text(
                "❌ មិនអាចដំណើការរូបភាពបានទេ។ "
                "សូមសាករូបភាពច្បាស់ជាងនេះ ឬផ្ញើជាអក្សរ។"
            )
        return

    with suppress(Exception):
        await status.delete()

    await send_markdown(message.chat.id, answer)


@dp.message()
async def unsupported_message(message: Message):
    await send_markdown(
        message.chat.id,
        "សូមផ្ញើ *អក្សរ* ឬ *រូបភាព*។"
    )


# ---------- FastAPI health check + Telegram polling ----------

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()

    me = await bot.get_me()
    logging.info("Starting bot: @%s", me.username)

    polling_task = asyncio.create_task(
        dp.start_polling(
            bot,
            close_bot_session=False,
            handle_signals=False
        )
    )

    try:
        yield
    finally:
        polling_task.cancel()

        with suppress(asyncio.CancelledError):
            await polling_task

        await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {
        "ok": True,
        "service": "telegram-gemini-bot"
    }


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000"))
    )
