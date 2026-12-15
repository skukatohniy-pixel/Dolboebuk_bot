import html
import logging
import os
import re
import sqlite3
import time
from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

OWNER_USERNAME = os.getenv("OWNER_USERNAME", "M_MoRi_Mi").lstrip("@").lower()
OWNER_CHAT_ID = os.getenv("OWNER_CHAT_ID")

MAX_HISTORY_MESSAGES = int(os.getenv("MAX_HISTORY_MESSAGES", "40"))
DB_PATH = os.getenv("CHAT_DB_PATH", "chat_history.db")

DEFAULT_SUGGESTION_PROMPT = """Ты — мой личный помощник для переписок в Telegram. Я подключил тебя к своим чатам, но ты НЕ отвечаешь собеседникам сам — вместо этого ты анализируешь историю диалога и предлагаешь МНЕ 3 лучших варианта ответа в моём стиле.

Правила моего стиля:
- Спокойно, по-дружески, естественно и с лёгким юмором. Никакого мата, хамства и грубости.
- Коротко и по-простому, как с телефона (1–2 коротких предложения в одну строку).
- Первое слово обычно с заглавной буквы, точки в конце не ставь, запятых по минимуму.
- Никакого официоза, канцелярита и фраз вроде «Чем могу помочь?» или «Отличный вопрос».
- Используй обычную разговорную лексику («четам», «щас», «прост», «тип», «норм», «варик», «хз», «окей») — умеренно и к месту.
- Учитывай всю предыдущую историю переписки с этим человеком.

Формат твоего ответа (строго придерживайся его):
Если собеседник прислал голосовое или кружок — сначала в 1 строку напиши:
Суть: <кратко, что он сказал или показал>

Затем предложи ровно 3 варианта ответа в моём стиле (каждый строго с новой строки):
1) <короткий базовый вариант>
2) <вариант чуть поразвёрнутее или с лёгким юмором>
3) <ещё один естественный вариант под другой настрой>"""

DEFAULT_DM_PROMPT = """Ты — мой личный AI-ассистент в Telegram. Отвечай коротко, по делу и в разговорном дружелюбном стиле без мата и официоза."""

SUGGESTION_PROMPT = os.getenv("SYSTEM_PROMPT", DEFAULT_SUGGESTION_PROMPT)

TELEGRAM_MAX_LENGTH = 4096

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

if not TELEGRAM_BOT_TOKEN or not GEMINI_API_KEY:
    raise RuntimeError(
        "Не заданы TELEGRAM_BOT_TOKEN и/или GEMINI_API_KEY в переменных окружения или .env"
    )

genai_client = genai.Client(api_key=GEMINI_API_KEY)
dm_chats: dict[int, object] = {}


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_key TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_key, id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS suggestions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bc_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                session_key TEXT NOT NULL,
                reply_text TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
            """
        )


def set_setting(key: str, value: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_setting(key: str) -> str | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def save_history_message(session_key: str, role: str, text: str) -> None:
    if not text:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (session_key, role, text, created_at) VALUES (?, ?, ?, ?)",
            (session_key, role, text, time.time()),
        )


def load_history(session_key: str) -> list[types.Content]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT role, text FROM (
                SELECT id, role, text
                FROM messages
                WHERE session_key = ?
                ORDER BY id DESC
                LIMIT ?
            ) ORDER BY id ASC
            """,
            (session_key, MAX_HISTORY_MESSAGES),
        ).fetchall()

    return [
        types.Content(role=role, parts=[types.Part.from_text(text=text)])
        for role, text in rows
    ]


def save_suggestion(bc_id: str, chat_id: int, session_key: str, reply_text: str) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            INSERT INTO suggestions (bc_id, chat_id, session_key, reply_text, sent, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (bc_id, chat_id, session_key, reply_text, time.time()),
        )
        return int(cursor.lastrowid)


def get_suggestion(suggestion_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT bc_id, chat_id, session_key, reply_text, sent FROM suggestions WHERE id = ?",
            (suggestion_id,),
        ).fetchone()


def mark_suggestion_sent(suggestion_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE suggestions SET sent = 1 WHERE id = ?", (suggestion_id,))


def parse_reply_options(text: str) -> list[str]:
    options: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^\s*[1-3][).]\s+(.+)$", line)
        if match:
            option = match.group(1).strip()
            if option:
                options.append(option)
    return options[:3]


async def resolve_owner_chat_id(
    context: ContextTypes.DEFAULT_TYPE,
    business_connection_id: str | None = None,
) -> int | None:
    if OWNER_CHAT_ID:
        return int(OWNER_CHAT_ID)

    saved = get_setting("owner_chat_id")
    if saved:
        return int(saved)

    if business_connection_id:
        try:
            bc = await context.bot.get_business_connection(business_connection_id)
            if bc and bc.user_chat_id:
                set_setting("owner_chat_id", str(bc.user_chat_id))
                return bc.user_chat_id
        except Exception as exc:
            logger.warning("Не удалось получить business_connection: %s", exc)

    return None


def format_chat_reference(msg: Message) -> str:
    chat = msg.chat
    title = chat.full_name or chat.title or f"ID {chat.id}"
    safe_title = html.escape(title)

    if chat.username:
        username = html.escape(chat.username)
        return f'<a href="https://t.me/{username}">{safe_title}</a> (@{username})'

    return f'<a href="tg://user?id={chat.id}">{safe_title}</a>'


async def build_gemini_input(msg: Message):
    if msg.text:
        return msg.text, msg.text, msg.text

    if msg.voice:
        tg_file = await msg.voice.get_file()
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        prompt = "Собеседник отправил голосовое сообщение. Кратко передай суть и предложи 3 варианта ответа."
        return (
            [types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"), prompt],
            "[Голосовое сообщение]",
            "Голосовое сообщение",
        )

    if msg.video_note:
        tg_file = await msg.video_note.get_file()
        video_bytes = bytes(await tg_file.download_as_bytearray())
        prompt = "Собеседник отправил видеосообщение (кружок). Кратко передай суть и предложи 3 варианта ответа."
        return (
            [types.Part.from_bytes(data=video_bytes, mime_type="video/mp4"), prompt],
            "[Видеосообщение]",
            "Видеосообщение (кружок)",
        )

    return None, "", ""


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg:
        return

    chat_id = update.effective_chat.id
    dm_chats.pop(chat_id, None)

    username = (msg.from_user.username or "").lower() if msg.from_user else ""
    if not OWNER_USERNAME or username == OWNER_USERNAME:
        set_setting("owner_chat_id", str(chat_id))
        await msg.reply_text(
            "Чат привязан. Теперь я запоминаю переписку, кидаю сюда 3 варианта ответа и кнопки для мгновенной отправки."
        )
    else:
        await msg.reply_text("Четам")


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    dm_chats.pop(chat_id, None)
    await update.message.reply_text("Ок забыл")


async def handle_dm_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not (msg.text or msg.voice or msg.video_note):
        return

    chat_id = msg.chat_id
    username = (msg.from_user.username or "").lower() if msg.from_user else ""
    if OWNER_USERNAME and username == OWNER_USERNAME:
        set_setting("owner_chat_id", str(chat_id))

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    try:
        gemini_input, _, _ = await build_gemini_input(msg)
        if not gemini_input:
            return
        if chat_id not in dm_chats:
            dm_chats[chat_id] = genai_client.aio.chats.create(
                model=GEMINI_MODEL,
                config=types.GenerateContentConfig(system_instruction=DEFAULT_DM_PROMPT),
            )
        response = await dm_chats[chat_id].send_message(gemini_input)
        text = (response.text or "Хз").strip()
        for i in range(0, len(text), TELEGRAM_MAX_LENGTH):
            await msg.reply_text(text[i : i + TELEGRAM_MAX_LENGTH])
    except Exception as exc:
        logger.exception("Ошибка в личном чате с ботом: %s", exc)
        await msg.reply_text("Не удалось получить ответ от Gemini API.")


async def handle_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if not msg or not (msg.text or msg.voice or msg.video_note):
        return

    bc_id = msg.business_connection_id
    session_key = f"biz:{bc_id}:{msg.chat_id}"

    # Твои собственные ответы в чате запоминаем как роль model и ничего не подсказываем
    if msg.from_user and msg.from_user.id != msg.chat_id:
        if msg.text:
            save_history_message(session_key, "model", msg.text)
        elif msg.voice:
            save_history_message(session_key, "model", "[Моё голосовое сообщение]")
        elif msg.video_note:
            save_history_message(session_key, "model", "[Моё видеосообщение]")
        return

    owner_chat_id = await resolve_owner_chat_id(context, bc_id)

    try:
        gemini_input, history_text, preview_text = await build_gemini_input(msg)
        if not gemini_input:
            return

        history = load_history(session_key)
        chat = genai_client.aio.chats.create(
            model=GEMINI_MODEL,
            config=types.GenerateContentConfig(system_instruction=SUGGESTION_PROMPT),
            history=history,
        )
        response = await chat.send_message(gemini_input)
        suggestions_text = (response.text or "").strip()

        save_history_message(session_key, "user", history_text)

        if not owner_chat_id:
            logger.warning(
                "Не найден chat_id владельца (@%s). Напиши /start боту в личку.", OWNER_USERNAME
            )
            return

        options = parse_reply_options(suggestions_text)
        keyboard_rows = []
        for idx, option in enumerate(options, start=1):
            sug_id = save_suggestion(bc_id, msg.chat_id, session_key, option)
            short_label = option if len(option) <= 28 else f"{option[:25]}..."
            keyboard_rows.append(
                [InlineKeyboardButton(f"Отправить {idx}: {short_label}", callback_data=f"send:{sug_id}")]
            )

        reply_markup = InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None

        chat_ref = format_chat_reference(msg)
        safe_preview = html.escape(preview_text)
        safe_suggestions = html.escape(suggestions_text or "Не удалось сгенерировать варианты.")

        notification = (
            f"<b>Чат:</b> {chat_ref}\n"
            f"<b>Сообщение:</b> {safe_preview}\n\n"
            f"<b>Варианты ответа:</b>\n{safe_suggestions}"
        )

        if len(notification) > TELEGRAM_MAX_LENGTH:
            notification = notification[: TELEGRAM_MAX_LENGTH - 3] + "..."

        await context.bot.send_message(
            chat_id=owner_chat_id,
            text=notification,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=reply_markup,
        )
    except Exception as exc:
        logger.exception("Ошибка при генерации подсказки: %s", exc)
        if owner_chat_id:
            await context.bot.send_message(
                chat_id=owner_chat_id,
                text="Не удалось подготовить варианты ответа (ошибка Gemini API).",
            )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return

    try:
        suggestion_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Некорректная кнопка", show_alert=True)
        return

    row = get_suggestion(suggestion_id)
    if not row:
        await query.answer("Вариант устарел (сервер перезагружался).", show_alert=True)
        return

    bc_id, target_chat_id, session_key, reply_text, already_sent = row
    if already_sent:
        await query.answer("Этот ответ уже отправлен.", show_alert=True)
        return

    try:
        await context.bot.send_message(
            chat_id=target_chat_id,
            text=reply_text,
            business_connection_id=bc_id,
        )
        mark_suggestion_sent(suggestion_id)
        save_history_message(session_key, "model", reply_text)

        await query.answer("Отправлено!")
        if query.message:
            old_html = query.message.text_html or html.escape(query.message.text or "")
            updated_text = f"{old_html}\n\n<b>✅ Отправлено:</b> {html.escape(reply_text)}"
            if len(updated_text) <= TELEGRAM_MAX_LENGTH:
                await query.edit_message_text(
                    text=updated_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=None,
                )
            else:
                await query.edit_message_reply_markup(reply_markup=None)
    except Exception as exc:
        logger.exception("Ошибка при отправке ответа по кнопке: %s", exc)
        await query.answer("Не удалось отправить сообщение собеседнику.", show_alert=True)


def main() -> None:
    init_db()
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(CallbackQueryHandler(handle_callback, pattern=r"^send:\d+$"))
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE
            & (filters.TEXT | filters.VOICE | filters.VIDEO_NOTE)
            & ~filters.COMMAND,
            handle_dm_message,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.UpdateType.BUSINESS_MESSAGE
            & (filters.TEXT | filters.VOICE | filters.VIDEO_NOTE),
            handle_business_message,
        )
    )

    webhook_base = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if webhook_base:
        port = int(os.getenv("PORT", "10000"))
        webhook_url = f"{webhook_base.rstrip('/')}/{TELEGRAM_BOT_TOKEN}"
        logger.info("Бот запущен в режиме webhook на порту %s (модель: %s)...", port, GEMINI_MODEL)
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path=TELEGRAM_BOT_TOKEN,
            webhook_url=webhook_url,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        logger.info("Бот запущен в режиме polling (модель: %s)...", GEMINI_MODEL)
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
