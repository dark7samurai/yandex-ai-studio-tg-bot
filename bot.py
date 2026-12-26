"""
Личный Telegram-бот -> Alice AI ART (Yandex AI Studio, Images API)
Промт -> картинка -> фото в чат. Только для владельца бота.

Секреты берутся из переменных окружения (не хранить в коде!):
  BOT_TOKEN        — токен бота от @BotFather
  YANDEX_API_KEY   — API-ключ сервисного аккаунта Yandex Cloud
  YANDEX_FOLDER_ID — ID каталога Yandex Cloud

Формат промта: просто текст — рисуется в текущем аспекте (по умолчанию 1:1).
Команда /size — меню выбора аспекта (запоминается).
Префикс «16:9 », «9:16 », «4:3 », «3:4 », «1:1 » в сообщении перекрывает аспект для одного промта.
"""

import asyncio
import base64
import logging
import os

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, KeyboardButton, Message, ReplyKeyboardMarkup

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("tg-art-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
YANDEX_API_KEY = os.environ["YANDEX_API_KEY"]
FOLDER_ID = os.environ["YANDEX_FOLDER_ID"]

# OpenAI-совместимый Images API AI Studio (актуальный путь генерации картинок)
IMAGES_URL = "https://ai.api.cloud.yandex.net/v1/images/generations"

MAX_PROMPT = 480          # лимит промта Images API — 500 символов
REQUEST_TIMEOUT = 180     # сек макс. ожидания ответа API

# Модель задаётся через env; по умолчанию — актуальная Alice AI ART 3.0
YANDEX_MODEL = os.getenv("YANDEX_MODEL", "aliceai-image-art-3.0")

# Доступные размеры Images API -> маппинг соотношений
SIZE_MAP = {
    "1:1": "1024x1024",
    "16:9": "1792x1024",
    "9:16": "1024x1792",
    "4:3": "1024x1024",   # ближайший поддерживаемый размер
    "3:4": "1024x1024",
}

bot: Bot = None  # noqa: N816 — инициализируется в main()

# Выбранный аспект по умолчанию: user_id -> "16:9" и т.п. (живёт в памяти, при рестарте сбрасывается на 1:1)
user_aspect: dict[int, str] = {}


class AspectStates(StatesGroup):
    choosing = State()


def parse_ratio(text: str, default: str = "1:1") -> tuple[str, str, str]:
    """Из '16:9 космос' -> ('16', '9', 'космос'). Иначе — default и текст целиком."""
    parts = text.split(maxsplit=1)
    if parts and parts[0] in SIZE_MAP:
        wr, hr = parts[0].split(":")
        return wr, hr, (parts[1] if len(parts) > 1 else "")
    wr, hr = default.split(":")
    return wr, hr, text


def size_keyboard() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=r) for r in ("1:1", "4:3", "3:4")],
        [KeyboardButton(text=r) for r in ("16:9", "9:16")],
        [KeyboardButton(text="/cancel")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


async def _generate_and_send(message: Message, wr: str, hr: str, prompt: str, status: Message) -> None:
    headers = {
        "Authorization": f"Api-Key {YANDEX_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": f"art://{FOLDER_ID}/{YANDEX_MODEL}",
        "prompt": prompt,
        "size": SIZE_MAP.get(f"{wr}:{hr}", "1024x1024"),
    }

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as session:
            async with session.post(IMAGES_URL, json=body, headers=headers) as resp:
                if resp.status != 200:
                    detail = ""
                    try:
                        detail = (await resp.json()).get("message", "")
                    except Exception:
                        pass
                    hints = {
                        401: "Yandex отклонил ключ (401) — проверь YANDEX_API_KEY",
                        403: "Нет прав на генерацию (403)",
                        404: "Эндпоинт или модель не найдены (404)",
                        429: "Лимит запросов (429) — подожди минуту",
                    }
                    msg = hints.get(resp.status, f"Ошибка API {resp.status}")
                    raise RuntimeError(f"{msg} | Яндекс сказал: {detail}")
                data = await resp.json()

        items = data.get("data") or []
        if not items or not items[0].get("b64_json"):
            raise RuntimeError(f"Яндекс вернул ответ без картинки: {str(data)[:300]}")
        img = base64.b64decode(items[0]["b64_json"])
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка генерации")
        await status.edit_text(f"Не вышло: {e}")
        return

    caption = f"промт: {prompt[:200]}"
    await message.answer_photo(
        BufferedInputFile(img, filename="art.jpg"),
        caption=caption,
    )
    await status.delete()


async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Это личный арт-бот.\n"
        "Просто пришли промт — верну картинку (Alice AI ART).\n\n"
        "/size — выбрать соотношение сторон (1:1, 4:3, 3:4, 16:9, 9:16).\n"
        "Выбор запоминается; префиксом («16:9 промт…») можно задать аспект для одного промта."
    )


async def cmd_size(message: Message, state: FSMContext) -> None:
    current = user_aspect.get(message.from_user.id, "1:1")
    await state.set_state(AspectStates.choosing)
    await message.answer(
        f"Текущий аспект по умолчанию: {current}.\n"
        "Выбери новый — он станет дефолтом для следующих промтов.\n"
        "/cancel — оставить как есть.",
        reply_markup=size_keyboard(),
    )


async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Ок, ничего не меняю.", reply_markup=ReplyKeyboardMarkup(keyboard=[], resize_keyboard=True))


async def on_aspect_choice(message: Message, state: FSMContext) -> None:
    choice = message.text.strip()
    if choice in SIZE_MAP:
        user_aspect[message.from_user.id] = choice
        await state.clear()
        await message.answer(
            f"Принято: {choice} — теперь это дефолт.\n"
            "Обычный промт нарисуется в нём; «16:9 промт…» перекроет для одного сообщения.",
            reply_markup=ReplyKeyboardMarkup(keyboard=[], resize_keyboard=True),
        )
        return
    if choice.startswith("/"):
        return  # команды обработает router ниже
    await message.answer("Выбери вариант из кнопок или /cancel.")


async def on_prompt(message: Message, state: FSMContext) -> None:
    default = user_aspect.get(message.from_user.id, "1:1")
    wr, hr, prompt = parse_ratio(message.text.strip(), default)
    if not prompt:
        await message.answer("Пустой промт. Напиши, что нарисовать)")
        return

    truncated = False
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT]
        truncated = True

    log.info("Промт от %s (%s): %s", message.from_user.id, f"{wr}:{hr}", prompt[:80])
    await bot.send_chat_action(message.chat.id, "upload_photo")
    status = await message.answer(f"Рисую ({wr}:{hr})…")

    await _generate_and_send(message, wr, hr, prompt, status)

    if truncated:
        await message.answer("Промт длиннее 480 символов — обрезал до лимита API.")


def main() -> None:
    global bot
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_size, Command("size"))
    dp.message.register(cmd_cancel, Command("cancel"))
    dp.message.register(on_aspect_choice, AspectStates.choosing)
    dp.message.register(on_prompt, F.text)
    log.info("Бот запущен")
    asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
