"""
Личный Telegram-бот -> Alice AI ART (Yandex AI Studio, Images API)
Промт -> картинка -> фото в чат. Только для владельца бота.

Секреты берутся из переменных окружения (не хранить в коде!):
  BOT_TOKEN        — токен бота от @BotFather
  YANDEX_API_KEY   — API-ключ сервисного аккаунта Yandex Cloud
  YANDEX_FOLDER_ID — ID каталога Yandex Cloud

Формат промта: просто текст — квадрат 1:1.
Начни сообщение с "16:9 " или "9:16 " — будет широкий/высокий кадр.
"""

import asyncio
import base64
import logging
import os

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import BufferedInputFile, Message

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


def parse_ratio(text: str) -> tuple[str, str, str]:
    """Из '16:9 космос' -> ('16', '9', 'космос'). Иначе ('1', '1', текст)."""
    parts = text.split(maxsplit=1)
    if parts and parts[0] in SIZE_MAP:
        wr, hr = parts[0].split(":")
        return wr, hr, (parts[1] if len(parts) > 1 else "")
    return "1", "1", text


async def generate_image(session: aiohttp.ClientSession, prompt: str, wr: str, hr: str) -> bytes:
    headers = {
        "Authorization": f"Api-Key {YANDEX_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": f"art://{FOLDER_ID}/{YANDEX_MODEL}",
        "prompt": prompt,
        "size": SIZE_MAP.get(f"{wr}:{hr}", "1024x1024"),
    }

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
    return base64.b64decode(items[0]["b64_json"])


async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Это личный арт-бот.\n"
        "Просто пришли промт — верну картинку (Alice AI ART).\n\n"
        "Соотношение сторон: начни сообщение с 16:9 (широкий кадр)\n"
        "или 9:16 (высокий). Дефолт — 1:1.\n"
        "Например: «16:9 дракон на закате, акварель»"
    )


async def on_prompt(message: Message) -> None:
    wr, hr, prompt = parse_ratio(message.text.strip())
    if not prompt:
        await message.answer("Пустой промт. Напиши, что нарисовать)")
        return

    truncated = False
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT]
        truncated = True

    log.info("Промт от %s (%s): %s", message.from_user.id, f"{wr}:{hr}", prompt[:80])
    await bot.send_chat_action(message.chat.id, "upload_photo")
    status = await message.answer("Рисую…")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as session:
            img = await generate_image(session, prompt, wr, hr)
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка генерации")
        await status.edit_text(f"Не вышло: {e}")
        return

    caption = f"промт: {prompt[:200]}"
    if truncated:
        caption += " …"
    await message.answer_photo(
        BufferedInputFile(img, filename="art.jpg"),
        caption=caption,
    )
    await status.delete()


def main() -> None:
    global bot
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(cmd_start, CommandStart())
    dp.message.register(on_prompt, F.text)
    log.info("Бот запущен")
    asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
