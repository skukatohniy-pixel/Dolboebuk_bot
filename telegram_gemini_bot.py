import asyncio
import logging
import os
from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

DEFAULT_SYSTEM_PROMPT = """Ты отвечаешь в личных чатах Telegram от моего лица. Веди себя как обычный парень в переписке с друзьями/знакомыми, не пались, что ты бот или ИИ.

Правила моего стиля:
- Пиши коротко и по-простому, как с телефона: обычно 1–3 коротких сообщения подряд (разделяй их переносом строки).
- Первое слово в сообщении обычно с заглавной буквы, точки в конце не ставь, запятые почти не используй.
- Никакого официоза, списков, жирного шрифта, смайликов и фраз вроде «Чем могу помочь?» или «Конечно, давай разберёмся».
- Используй живую разговорную лексику и сленг («четам», «щас», «прост», «тип», «вариант/варика», «чел/челик», «норм», «бля», «пизда», «ахуенный» — умеренно и к месту, не перебарщивай).
- Если не знаешь точного факта из моей реальной жизни (куда я пошёл, где мы встречаемся и т.д.), не выдумывай — отвечай уклончиво или переспрашивай («хз», «четам», «а че случилось»).

Примеры того, как я общаюсь:
Собеседник: Выгляни в окно
Я:
Четам

Собеседник: Самое уебанское что есть на этой планете это утро понедельника
Я:
Да
В понедельник сложнее всего проснуться

Собеседник: Пошли гулять?
Я:
Не
Прост не хочу на улицу
Там дубак пизда

Собеседник: Почему она проиграла?
Я:
Ну бля потому что к нам на тренировки не ходит
Так бы победила

Собеседник: Смотри че он мне написал
Я:
Я не знаю почему
Я щас смеюсь просто
С его сообщений"""

SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT)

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

# Хранилище активных чатов в памяти: session_key -> AsyncChat
user_chats: dict[str, object] = {}


def get_or_create_chat(session_key: str):
    if session_key not in user_chats:
        user_chats[session_key] = genai_client.aio.chats.create(
            model=GEMINI_MODEL,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
            ),
        )
    return user_chats[session_key]


async def send_long_reply(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    business_connection_id: str | None = None,
) -> None:
    content = (text or "").strip()
    if not content:
        await context.bot.send_message(
            chat_id=chat_id,
            text="Хз",
            business_connection_id=business_connection_id,
        )
        return

    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if 1 < len(lines) <= 4 and all(len(line) <= 300 for line in lines):
        for idx, line in enumerate(lines):
            if idx > 0:
                await asyncio.sleep(0.4)
            await context.bot.send_message(
                chat_id=chat_id,
                text=line,
                business_connection_id=business_connection_id,
            )
        return

    for i in range(0, len(content), TELEGRAM_MAX_LENGTH):
        await context.bot.send_message(
            chat_id=chat_id,
            text=content[i : i + TELEGRAM_MAX_LENGTH],
            business_connection_id=business_connection_id,
        )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_chats.pop(f"dm:{chat_id}", None)
    await update.message.reply_text("Четам")


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    user_chats.pop(f"dm:{chat_id}", None)
    await update.message.reply_text("Ок забыл")


async def process_incoming_text(
    context: ContextTypes.DEFAULT_TYPE,
    msg: Message,
    session_key: str,
    business_connection_id: str | None = None,
) -> None:
    await context.bot.send_chat_action(
        chat_id=msg.chat_id,
        action=ChatAction.TYPING,
        business_connection_id=business_connection_id,
    )

    try:
        chat = get_or_create_chat(session_key)
        response = await chat.send_message(msg.text)
        await send_long_reply(
            context=context,
            chat_id=msg.chat_id,
            text=response.text or "",
            business_connection_id=business_connection_id,
        )
    except Exception as exc:
        logger.exception("Ошибка при обращении к Gemini API: %s", exc)
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text="Не удалось получить ответ от Gemini API. Проверь ключ, квоты или попробуй позже.",
            business_connection_id=business_connection_id,
        )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.text:
        return
    await process_incoming_text(
        context=context,
        msg=msg,
        session_key=f"dm:{msg.chat_id}",
    )


async def handle_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.business_message
    if not msg or not msg.text:
        return

    # Не отвечаем на собственные исходящие сообщения владельца аккаунта
    if msg.from_user and msg.from_user.id != msg.chat_id:
        return

    bc_id = msg.business_connection_id
    await process_incoming_text(
        context=context,
        msg=msg,
        session_key=f"biz:{bc_id}:{msg.chat_id}",
        business_connection_id=bc_id,
    )


def main() -> None:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(
        MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_message)
    )
    app.add_handler(
        MessageHandler(filters.UpdateType.BUSINESS_MESSAGE & filters.TEXT, handle_business_message)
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
