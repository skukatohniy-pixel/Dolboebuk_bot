import logging
import os
from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

SYSTEM_PROMPT = (
    "Ты — умный, живой и полезный AI-ассистент в Telegram. "
    "Отвечай по делу, понятно и естественно на языке пользователя."
)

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

# Хранилище активных чатов в памяти: chat_id -> AsyncChat
user_chats: dict[int, object] = {}


def get_or_create_chat(chat_id: int):
    if chat_id not in user_chats:
        user_chats[chat_id] = genai_client.aio.chats.create(
            model=GEMINI_MODEL,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
            ),
        )
    return user_chats[chat_id]


async def send_long_message(update: Update, text: str) -> None:
    if not text:
        await update.message.reply_text("Модель вернула пустой ответ.")
        return
    for i in range(0, len(text), TELEGRAM_MAX_LENGTH):
        await update.message.reply_text(text[i : i + TELEGRAM_MAX_LENGTH])


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_chats.pop(chat_id, None)
    await update.message.reply_text(
        "Привет! Я AI-бот на базе Gemini. Пиши любой вопрос — контекст диалога сохраняется.\n"
        "Команда /clear сбросит историю разговора."
    )


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_chats.pop(chat_id, None)
    await update.message.reply_text("Контекст диалога очищен. Начинаем с чистого листа.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    chat_id = update.effective_chat.id
    user_text = update.message.text

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    try:
        chat = get_or_create_chat(chat_id)
        response = await chat.send_message(user_text)
        await send_long_message(update, response.text or "")
    except Exception as exc:
        logger.exception("Ошибка при обращении к Gemini API: %s", exc)
        await update.message.reply_text(
            "Не удалось получить ответ от Gemini API. Проверь ключ, квоты или попробуй позже."
        )


def main() -> None:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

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
