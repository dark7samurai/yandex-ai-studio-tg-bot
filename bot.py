"""
Личный Telegram-бот -> Alice AI ART (Yandex AI Studio, Images API)
Промт -> картинка -> фото в чат. Только для владельца бота.

Секреты берутся из переменных окружения (не хранить в коде!):
  BOT_TOKEN        — токен бота от @BotFather
  YANDEX_API_KEY   — API-ключ сервисного аккаунта Yandex Cloud
  YANDEX_FOLDER_ID — ID каталога Yandex Cloud

Команды: /start, /menu, /stat, /help, /models, /balance
Меню (инлайн-кнопки): Аспект, Качество (Стандарт/HD/2K), Статистика, Баланс, Оживить, ссылки (Шедеврум, Yandex AI), Справка.
Префикс «16:9 », «9:16 », «4:3 », «3:4 », «1:1 » в промте меняет аспект на один промт.
Настройки и статистика живут в /app/data/art_store.json (переживают рестарты).
"""

import asyncio
import base64
import datetime as dt
import json
import logging
import os

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("tg-art-bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
YANDEX_API_KEY = os.environ["YANDEX_API_KEY"]
FOLDER_ID = os.environ["YANDEX_FOLDER_ID"]

# OAuth-токен для Billing API (он не принимает Api-Key). Необязателен,
# но без него /balance вернёт 401 от Billing API.
YANDEX_OAUTH_TOKEN = os.getenv("YANDEX_OAUTH_TOKEN", "")

# OpenAI-совместимый Images API AI Studio
IMAGES_URL = "https://ai.api.cloud.yandex.net/v1/images/generations"

MAX_PROMPT = 480          # лимит промта Images API — 500 символов
REQUEST_TIMEOUT = 180     # сек макс. ожидания ответа API

# Модель задаётся через env; по умолчанию — актуальная Alice AI ART 3.0
YANDEX_MODEL = os.getenv("YANDEX_MODEL", "aliceai-image-art-3.0")

# Хранилище (переживает рестарты): настройки + статистика
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
STORE_PATH = os.path.join(DATA_DIR, "art_store.json")

ASPECTS = {"1:1": (1, 1), "4:3": (4, 3), "3:4": (3, 4), "16:9": (16, 9), "9:16": (9, 16)}
ASPECT_LABELS = {"1:1": "квадрат", "4:3": "альбомный", "3:4": "портретный", "16:9": "широкий", "9:16": "высокий"}
QUALITY_BASE = {"std": 1024, "hd": 1536, "2k": 2048}
QUALITY_LABELS = {"std": "Стандарт (~1024)", "hd": "HD (~1536)", "2k": "2K (~2048, эксперимент)"}

# Кандидаты моделей для /models (probe с пустым промтом — без генерации и расходов)
MODEL_CANDIDATES = [
    "aliceai-image-art-3.0",
    "aliceai-image-art-2.0",
    "yandex-image-art-3.0",
    "yandex-art-2.0",
    "yandex-art/latest",
]

# Внешние сервисы Яндекса для кнопок меню
URL_AISTUDIO = "https://aistudio.yandex.ru/ru"
URL_SHEDEV_RUM = "https://shedevrum.ai"
URL_YANDEX_AI = "https://yandex.com.tr/ai"

# Billing API (баланс биллинг-аккаунта)
BILLING_URL = "https://billing.api.cloud.yandex.net/billing/v1/billingAccounts"

bot: Bot = None  # noqa: N816 — инициализируется в main()


# ---------------- Хранилище ----------------

def _default_store() -> dict:
    return {
        "settings": {},
        "stats": {
            "total": 0,
            "failures": 0,
            "by_date": {},
            "by_quality": {},
            "recent": [],
        },
    }


def _load_store() -> dict:
    try:
        with open(STORE_PATH, "r", encoding="utf-8") as f:
            store = json.load(f)
        store.setdefault("settings", {})
        store.setdefault("stats", _default_store()["stats"])
        return store
    except Exception:
        return _default_store()


def _save_store(store: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(STORE_PATH, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False)
    except Exception:
        log.exception("Не удалось сохранить art_store.json")


STORE = _load_store()


def get_settings(user_id: int) -> dict:
    s = STORE["settings"].setdefault(str(user_id), {"aspect": "1:1", "quality": "std"})
    s.setdefault("aspect", "1:1")
    s.setdefault("quality", "std")
    return s


def compute_size(aspect: str, quality: str) -> str:
    base = QUALITY_BASE.get(quality, 1024)
    w, h = ASPECTS.get(aspect, (1, 1))
    if w >= h:
        width = base
        height = int(round(base * h / w / 8.0)) * 8
    else:
        height = base
        width = int(round(base * w / h / 8.0)) * 8
    return f"{max(width, 256)}x{max(height, 256)}"


def fmt_settings(user_id: int) -> str:
    s = get_settings(user_id)
    return f"{s['aspect']} ({ASPECT_LABELS[s['aspect']]}) · {QUALITY_LABELS[s['quality']]} → {compute_size(s['aspect'], s['quality'])}"


# ---------------- Клавиатуры меню ----------------

def kb_root() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📐 Аспект", callback_data="aspect")],
            [InlineKeyboardButton(text="🖼 Качество / разрешение", callback_data="quality")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="stats")],
            [InlineKeyboardButton(text="💰 Баланс", callback_data="balance")],
            [InlineKeyboardButton(text="🎬 Оживить", callback_data="animate")],
            [InlineKeyboardButton(text="🔮 Шедеврум", url=URL_SHEDEV_RUM)],
            [
                InlineKeyboardButton(text="🤖 Yandex AI", url=URL_YANDEX_AI),
                InlineKeyboardButton(text="ℹ️ Справка", callback_data="help"),
            ],
        ]
    )


def kb_aspects() -> InlineKeyboardMarkup:
    rows = []
    pairs = list(ASPECTS.items())
    for i in range(0, len(pairs), 2):
        row = [InlineKeyboardButton(text=f"{k} · {ASPECT_LABELS[k]}", callback_data=f"aspect:{k}") for k, _ in pairs[i:i + 2]]
        rows.append(row)
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_quality() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Стандарт ~1024", callback_data="quality:std")],
            [InlineKeyboardButton(text="HD ~1536", callback_data="quality:hd")],
            [InlineKeyboardButton(text="2K ~2048 (эксперимент)", callback_data="quality:2k")],
            [InlineKeyboardButton(text="← Назад", callback_data="menu")],
        ]
    )


def kb_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="← Назад", callback_data="menu")]])


ANIMATE_TEXT = (
    "🎬 Оживить арт через API нельзя — видеогенерация есть в сервисах Яндекса:\n\n"
    "• Алиса AI Студия — конструктор мультимодальных команд\n"
    "• Шедеврум — основное приложение для видео из картинок\n"
    "• Yandex AI — универсальный интерфейс (yandex.com.tr/ai)\n\n"
    "Выбирай кнопками ниже."
)


def kb_animate() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🛠 Алиса AI Студия", url=URL_AISTUDIO)],
            [InlineKeyboardButton(text="🔮 Шедеврум", url=URL_SHEDEV_RUM)],
            [InlineKeyboardButton(text="🤖 Yandex AI", url=URL_YANDEX_AI)],
            [InlineKeyboardButton(text="← Назад", callback_data="menu")],
        ]
    )


HELP_TEXT = (
    "ℹ️ Как пользоваться\n\n"
    "• Прислал промт — получаешь картинку в текущем аспекте и качестве.\n"
    "• Префикс в промте задаёт аспект для одного промта:\n"
    "  «16:9 дракон на закате» — широкий кадр.\n"
    "• /menu — настройки, статистика и справка.\n"
    "• /stat — статистика генераций.\n"
    "• /models — проверить, какие модели доступны ключу.\n"
    "• /balance — баланс биллинг-аккаунта (остаток гранта).\n"
    "• 🎬 Оживить картинку — через API недоступно: видеогенерация есть\n"
    "  в Алисе AI Студии, Шедевруме и Yandex AI (кнопка ведёт к ним).\n\n"
    "Официальные размеры Images API: 1024×1024, 1536×1024, 1024×1536.\n"
    "Нестандартные размеры (например, 2K) — эксперимент: если Яндекс их не примет,\n"
    "покажу его ответ дословно."
)


def stats_text() -> str:
    st = STORE["stats"]
    today = dt.date.today().isoformat()
    week_ago = (dt.date.today() - dt.timedelta(days=7)).isoformat()
    today_n = st["by_date"].get(today, 0)
    week_n = sum(n for d, n in st["by_date"].items() if d >= week_ago)
    fav = max(st["by_quality"], key=st["by_quality"].get) if st["by_quality"] else "—"
    lines = [
        "📊 Статистика артов",
        "",
        f"Всего сгенерировано: {st['total']}",
        f"Сегодня: {today_n}",
        f"За 7 дней: {week_n}",
        f"Неудачных попыток: {st['failures']}",
        f"Любимое качество: {QUALITY_LABELS.get(fav, fav)}",
    ]
    if st["recent"]:
        lines += ["", "Последние промты:"]
        for item in st["recent"][-5:][::-1]:
            lines.append(f"• [{item.get('ts', '?')[:16]}] {item.get('prompt', '')[:80]}")
    return "\n".join(lines)


def bump_stats(success: bool, quality: str, prompt: str) -> None:
    st = STORE["stats"]
    if success:
        st["total"] += 1
        today = dt.date.today().isoformat()
        st["by_date"][today] = st["by_date"].get(today, 0) + 1
        st["by_quality"][quality] = st["by_quality"].get(quality, 0) + 1
        st["recent"].append({"ts": dt.datetime.now().isoformat(timespec="seconds"), "prompt": prompt})
        st["recent"] = st["recent"][-10:]
    else:
        st["failures"] += 1
    _save_store(STORE)


# ---------------- Генерация ----------------

async def generate_image(session: aiohttp.ClientSession, prompt: str, size: str) -> bytes:
    headers = {
        "Authorization": f"Api-Key {YANDEX_API_KEY}",
        "Content-Type": "application/json",
    }
    body = {
        "model": f"art://{FOLDER_ID}/{YANDEX_MODEL}",
        "prompt": prompt,
        "size": size,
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


async def on_prompt(message: Message) -> None:
    text = message.text.strip()
    if text.startswith("/"):
        await message.answer("Неизвестная команда. Попробуй /menu")
        return

    s = get_settings(message.from_user.id)
    aspect = s["aspect"]
    prompt = text
    parts = text.split(maxsplit=1)
    if parts and parts[0] in ASPECTS and len(parts) > 1:
        aspect = parts[0]
        prompt = parts[1]

    if not prompt:
        await message.answer("Пустой промт. Напиши, что нарисовать)")
        return

    truncated = False
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT]
        truncated = True

    size = compute_size(aspect, s["quality"])
    log.info("Промт от %s (%s@%s): %s", message.from_user.id, aspect, s["quality"], prompt[:80])
    await bot.send_chat_action(message.chat.id, "upload_photo")
    status = await message.answer(f"Рисую {size}…")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as session:
            img = await generate_image(session, prompt, size)
        bump_stats(True, s["quality"], prompt)
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка генерации")
        bump_stats(False, s["quality"], prompt)
        await status.edit_text(f"Не вышло: {e}")
        return

    await message.answer_photo(
        BufferedInputFile(img, filename="art.jpg"),
        caption=f"промт: {prompt[:200]}",
    )
    await status.delete()
    if truncated:
        await message.answer("Промт длиннее 480 символов — обрезал до лимита API.")


# ---------------- Проверка моделей ----------------

def _classify_probe(status: int, detail: str) -> str:
    """Классификация ответа на probe-запрос с пустым промтом."""
    d = (detail or "").lower()
    if status == 200:
        return "✅ доступна (отвечает 200)"
    if status == 401:
        return f"🔑 ключ отклонён: {detail}"
    if status == 403 or "denied" in d or "not allowed" in d:
        return f"❌ нет доступа: {detail}"
    if status == 404:
        return f"❌ не найдена: {detail}"
    if status in (400, 422) and any(k in d for k in ("prompt", "empty", "invalid", "required", "текст")):
        return "✅ доступна (только промт пустой — это ок)"
    if status in (400, 422):
        return f"⚠️ 400: {detail}"
    return f"⚠️ HTTP {status}: {detail}"


async def cmd_models(message: Message) -> None:
    status = await message.answer("Проверяю модели…")
    headers = {
        "Authorization": f"Api-Key {YANDEX_API_KEY}",
        "Content-Type": "application/json",
    }
    lines = ["🧪 Доступные модели (art://<folder>/<модель>):", ""]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        for model in MODEL_CANDIDATES:
            body = {
                "model": f"art://{FOLDER_ID}/{model}",
                "prompt": "",
                "size": "1024x1024",
            }
            try:
                async with session.post(IMAGES_URL, json=body, headers=headers) as resp:
                    detail = ""
                    try:
                        detail = (await resp.json()).get("message", "")
                    except Exception:
                        pass
                    verdict = _classify_probe(resp.status, detail)
            except Exception as e:  # noqa: BLE001
                verdict = f"⚠️ сеть/таймаут: {e}"
            mark = "→ " if model == YANDEX_MODEL else ""
            lines.append(f"{mark}{model}\n{verdict}")
            await asyncio.sleep(0.5)
    lines += ["", f"Активная в боте: {YANDEX_MODEL}", "Проверка не тратит деньги: промт пустой, генерация не запускается."]
    await status.edit_text("\n".join(lines))


# ---------------- Баланс облака ----------------

def _fmt_amount(value) -> str:
    if isinstance(value, (int, float)):
        s = f"{value:,.2f}".replace(",", " ").replace(".", ",")
        return s
    return str(value) if value is not None else "—"


async def billing_text() -> str:
    if YANDEX_OAUTH_TOKEN:
        auth = f"Bearer {YANDEX_OAUTH_TOKEN}"
    else:
        auth = f"Api-Key {YANDEX_API_KEY}"
    headers = {
        "Authorization": auth,
        "Content-Type": "application/json",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.get(BILLING_URL, headers=headers) as resp:
                if resp.status != 200:
                    detail = ""
                    try:
                        detail = (await resp.json()).get("message", "")
                    except Exception:
                        pass
                    hint = ""
                    if resp.status == 401 and not YANDEX_OAUTH_TOKEN:
                        hint = " Billing API не принимает Api-Key — задай env YANDEX_OAUTH_TOKEN (OAuth-токен с oauth.yandex.ru, владелец биллинг-аккаунта)."
                    elif resp.status in (401, 403):
                        hint = " Нужны права на биллинг-аккаунт (владелец или billing.accounts.viewer)."
                    return f"Не вышло: HTTP {resp.status} | Яндекс сказал: {detail or '—'}{hint}"
                data = await resp.json()
    except Exception as e:  # noqa: BLE001
        return f"Ошибка сети/таймаут: {e}"

    accounts = data.get("billingAccounts") or []
    if not accounts:
        return "Биллинг-аккаунты для ключа не найдены."
    lines = ["💰 Баланс облака", ""]
    for a in accounts[:3]:
        lines.append(f"• {a.get('name', '—')} [{a.get('id', '')}]")
        lines.append(f"  Баланс: {_fmt_amount(a.get('balance'))} {a.get('currency', '')}")
        lines.append(f"  Статус: {'активен' if a.get('active') else 'неактивен'}")
    lines += ["", "Источник: Billing API Яндекса."]
    return "\n".join(lines)


async def cmd_balance(message: Message) -> None:
    status = await message.answer("Смотрю баланс…")
    await status.edit_text(await billing_text())


# ---------------- Меню и колбэки ----------------

async def cmd_start(message: Message) -> None:
    await message.answer(
        "Привет! Это личный арт-бот (Alice AI ART).\n"
        "Просто пришли промт — верну картинку.\n\n"
        "/menu — настройки, статистика, справка."
    )


async def cmd_menu(message: Message) -> None:
    await message.answer(f"🎛 Главное меню\n\nТекущие настройки: {fmt_settings(message.from_user.id)}", reply_markup=kb_root())


async def cmd_stat(message: Message) -> None:
    await message.answer(stats_text())


async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


async def on_callback(query: CallbackQuery) -> None:
    data = query.data or ""
    uid = query.from_user.id
    text, kb = None, None

    if data == "menu":
        text = f"🎛 Главное меню\n\nТекущие настройки: {fmt_settings(uid)}"
        kb = kb_root()
    elif data == "aspect":
        text = f"📐 Выбери аспект.\nСейчас: {get_settings(uid)['aspect']}"
        kb = kb_aspects()
    elif data == "quality":
        text = f"🖼 Выбери качество (разрешение).\nСейчас: {QUALITY_LABELS[get_settings(uid)['quality']]}"
        kb = kb_quality()
    elif data == "stats":
        text = stats_text()
        kb = kb_back()
    elif data == "balance":
        text = await billing_text()
        kb = kb_back()
    elif data == "help":
        text = HELP_TEXT
        kb = kb_back()
    elif data == "animate":
        text = ANIMATE_TEXT
        kb = kb_animate()
    elif data.startswith("aspect:"):
        key = data.split(":", 1)[1]
        if key in ASPECTS:
            get_settings(uid)["aspect"] = key
            _save_store(STORE)
            text = f"✅ Аспект: {key} ({ASPECT_LABELS[key]}).\nКачество: {QUALITY_LABELS[get_settings(uid)['quality']]} → {compute_size(key, get_settings(uid)['quality'])}"
            kb = kb_root()
    elif data.startswith("quality:"):
        key = data.split(":", 1)[1]
        if key in QUALITY_BASE:
            get_settings(uid)["quality"] = key
            _save_store(STORE)
            s = get_settings(uid)
            text = f"✅ Качество: {QUALITY_LABELS[key]}.\nАспект: {s['aspect']} → {compute_size(s['aspect'], key)}"
            kb = kb_root()

    if text is not None:
        try:
            await query.message.edit_text(text, reply_markup=kb)
        except Exception:
            await query.message.answer(text, reply_markup=kb)
    await query.answer()


def main() -> None:
    global bot
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(cmd_start, CommandStart())
    dp.message.register(cmd_menu, Command("menu"))
    dp.message.register(cmd_stat, Command("stat"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_models, Command("models"))
    dp.message.register(cmd_balance, Command("balance"))
    dp.callback_query.register(on_callback, F.data)
    dp.message.register(on_prompt, F.text)
    log.info("Бот запущен")
    asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
