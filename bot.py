"""
Личный Telegram-бот -> YandexART (Yandex AI Studio)
Промт -> картинка -> фото в чат. Только для владельца бота.

Секреты берутся из переменных окружения (не хранить в коде!):
  BOT_TOKEN        — токен бота от @BotFather
  YANDEX_API_KEY   — API-ключ сервисного аккаунта Yandex Cloud
  YANDEX_FOLDER_ID — ID каталога Yandex Cloud

Формат промта: просто текст — квадрат 1:1.
Если начать сообщение с "16:9 ", "9:16 ", "4:3 " или "3:4 " — будет это соотношение.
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

ART_URL = "https://llm.api.cloud.yandex.net/foundationModels/v1/imageGenerationAsync"
OPS_URL = "https://llm.api.cloud.yandex.net/operations/{id}"

MAX_PROMPT = 1000          # мягкий предел длины промта
POLL_INTERVAL = 3          # сек между опросами операции
POLL_TIMEOUT = 180         # сек макс. ожидания генерации

# Основная модель + запасная: если Яндекс закрыл классический yandex-art/latest,
# автоматически пробуем актуальное имя модели из AI Studio.
YANDEX_MODEL = os.getenv("YANDEX_MODEL", "yandex-art/latest")
FALLBACK_MODEL = "aliceai-image-art-3.0"

bot: Bot = None  # noqa: N816 — инициализируется в main()


def parse_ratio(text: str) -> tuple[str, str, str]:
    """Из '16:9 космос' -> ('16', '9', 'космос'). Иначе ('1', '1', текст)."""
    parts = text.split(maxsplit=1)
    if parts and parts[0] in {"1:1", "4:3", "3:4", "16:9", "9:16"}:
        wr, hr = parts[0].split(":")
        return wr, hr, (parts[1] if len(parts) > 1 else "")
    return "1", "1", text


async def _poll_operation(session: aiohttp.ClientSession, op_id: str, headers: dict) -> bytes:
    waited = 0
    while waited < POLL_TIMEOUT:
        await asyncio.sleep(POLL_INTERVAL)
        waited += POLL_INTERVAL
        async with session.get(OPS_URL.format(id=op_id), headers=headers) as r:
            r.raise_for_status()
            op = await r.json()
        if op.get("done"):
            if op.get("error"):
                raise RuntimeError(f"Ошибка генерации: {op['error'].get('message', 'неизвестно')}")
            img_b64 = op.get("response", {}).get("image")
            if not img_b64:
                raise RuntimeError("В операции нет изображения")
            return base64.b64decode(img_b64)
    raise TimeoutError("Генерация не завершилась за 3 минуты — попробуй ещё раз позже")


async def generate_image(session: aiohttp.ClientSession, prompt: str, wr: str, hr: str) -> bytes:
    headers = {
        "Authorization": f"Api-Key {YANDEX_API_KEY}",
        "Content-Type": "application/json",
    }

    models = [YANDEX_MODEL]
    if FALLBACK_MODEL not in models:
        models.append(FALLBACK_MODEL)

    last_error: Exception | None = None
    for i, model in enumerate(models):
        body = {
            "modelUri": f"art://{FOLDER_ID}/{model}",
            "messages": [{"weight": "1", "text": prompt}],
            "generationOptions": {
                "aspectRatio": {"widthRatio": wr, "heightRatio": hr},
            },
        }

        async with session.post(ART_URL, json=body, headers=headers) as resp:
            if resp.status != 200:
                detail = ""
                try:
                    detail = (await resp.json()).get("message", "")
                except Exception:
                    pass
                hints = {
                    401: "Yandex отклонил ключ (401) — проверь YANDEX_API_KEY",
                    403: "Нет прав на генерацию (403)",
                    429: "Лимит запросов YandexART (429) — подожди минуту",
                }
                msg = hints.get(resp.status, f"Ошибка API {resp.status}")
                last_error = RuntimeError(f"{msg} | Яндекс сказал: {detail}")
                # Модель недоступна для каталога — пробуем следующую
                if resp.status == 403 and "denied" in detail.lower() and i + 1 < len(models):
                    log.warning("Модель %s недоступна (%s), пробую %s", model, detail, models[i + 1])
                    continue
                raise last_error
            data = await resp.json()

        op_id = data.get("id")
        if not op_id:
            raise RuntimeError(f"Яндекс не вернул операцию: {data}")

        return await _poll_operation(session, op_id, headers)

    raise last_error or RuntimeError("Не удалось сгенерировать изображение")


async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Это личный арт-бот.\n"
        "Просто пришли промт — верну картинку (YandexART).\n\n"
        "Соотношение сторон: начни сообщение с 16:9, 9:16, 4:3 или 3:4.\n"
        "Например: «16:9 дракон на закате, акварель»\n\n"
        "Дефолт — 1:1."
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

    log.info("Промт от %s (%s:%s): %s", message.from_user.id, wr, hr, prompt[:80])
    await bot.send_chat_action(message.chat.id, "upload_photo")
    status = await message.answer(f"Рисую ({wr}:{hr})…")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=POLL_TIMEOUT + 30)) as session:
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
