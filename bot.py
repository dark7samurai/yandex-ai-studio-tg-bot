"""
Личный Telegram-бот -> Alice AI ART (Yandex AI Studio, Images API)
Промт -> картинка -> фото в чат. Только для владельца бота.

Секреты берутся из переменных окружения (не хранить в коде!):
  BOT_TOKEN        — токен бота от @BotFather
  YANDEX_API_KEY   — API-ключ сервисного аккаунта Yandex Cloud
  YANDEX_FOLDER_ID — ID каталога Yandex Cloud

Команды: /start, /menu, /stat, /help, /models, /prompts
Меню (инлайн-кнопки): Старт|Перезапуск, Аспект, Качество (Стандарт/HD/2K), Прогоны (сколько картинок за промт), Промты, Статистика, Инструкция по промтам, Оживить арт (ссылки на сервисы), Техническое (биллинг для владельца, репозиторий), Справка.
Под свежей картинкой — кнопка «⭐ Сохранить промт» (один тап — промт в списке).
Серия: «⚡ Серия» под свежей картинкой или в карточке промта — N прогонов одним промтом (1/2/3/4/5/6/12/18/24) с подтверждением цены; каждая картинка — в чат и на Диск.
Прогоны по умолчанию: в меню «⚡ Прогоны» — каждый новый промт сам делает N прогонов (как выпадашка в webui-конструкторе).
Префикс «16:9 », «9:16 », «4:3 », «3:4 », «1:1 » в промте меняет аспект на один промт.
Настройки, статистика и сохранённые промты живут в /app/data/art_store.json (переживают рестарты).
"""

import asyncio
import base64
import datetime as dt
import hashlib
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

# Telegram-ID владельца (только цифры). Если задан — Биллинг в «Техническом»
# виден только ему; если пуст — видят все (доступ к боту уже ограничен в BotFather)
OWNER_ID = os.getenv("OWNER_ID", "").strip()

# OpenAI-совместимый Images API AI Studio
IMAGES_URL = "https://ai.api.cloud.yandex.net/v1/images/generations"

MAX_PROMPT = 480          # лимит промта Images API — 500 символов
REQUEST_TIMEOUT = 180     # сек макс. ожидания ответа API

# Модель задаётся через env; по умолчанию — актуальная Alice AI ART 3.0
YANDEX_MODEL = os.getenv("YANDEX_MODEL", "aliceai-image-art-3.0")

# Хранилище (переживает рестарты): настройки + статистика + промты
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
STORE_PATH = os.path.join(DATA_DIR, "art_store.json")

ASPECTS = {"1:1": (1, 1), "4:3": (4, 3), "3:4": (3, 4), "16:9": (16, 9), "9:16": (9, 16)}
ASPECT_LABELS = {"1:1": "квадрат", "4:3": "альбомный", "3:4": "портретный", "16:9": "широкий", "9:16": "высокий"}
QUALITY_BASE = {"std": 1024, "hd": 1536, "2k": 2048}
QUALITY_LABELS = {"std": "Стандарт (~1024)", "hd": "HD (~1536)", "2k": "2K (~2048, эксперимент)"}

# Бесплатный список моделей каталога (GET /v1/models) — по умолчанию в /models
MODELS_URL = "https://ai.api.cloud.yandex.net/v1/models"

# Остаток гранта каталога, ₽ (грубая оценка; точный баланс — в Биллинге).
# Обновляй в env GRANT_LEFT или прямо здесь.
GRANT_LEFT = float(os.getenv("GRANT_LEFT", "3478"))

# Кандидаты моделей для /models (fallback, если список недоступен)
MODEL_CANDIDATES = [
    "aliceai-image-art-3.0",
    "aliceai-image-art-2.0",
    "yandex-image-art-3.0",
    "yandex-art-2.0",
    "yandex-art/latest",
]

# Внешние сервисы для кнопок меню
URL_BILLING = "https://billing.yandex.cloud/"
URL_REPO = "https://github.com/dark7samurai/yandex-ai-studio-tg-bot"
URL_AISTUDIO = "https://aistudio.yandex.ru/ru"
URL_SHEDEV_RUM = "https://shedevrum.ai"
URL_YANDEX_AI = "https://yandex.com.tr/ai"
URL_BROWSER = "https://browser.yandex.ru"
URL_YA = "https://ya.ru"

# ---------------- Бэкап: Диск + канал ----------------
# Каждый арт: Диск (полный бэкап: jpg + json + index.jsonl) + приватный ТГ-канал (лента).
# Fail-open: если Диск или канал недоступны — ошибка глотается, генерация не страдает.
# env: DISK_ENABLED (по умолчанию 1), DISK_OAUTH_TOKEN (или YANDEX_OAUTH_TOKEN),
# DISK_ROOT, CHANNEL_ID

DISK_ENABLED = os.getenv("DISK_ENABLED", "1") == "1"
DISK_TOKEN = os.getenv("DISK_OAUTH_TOKEN", "") or os.getenv("YANDEX_OAUTH_TOKEN", "")
DISK_ROOT = os.getenv("DISK_ROOT", "ИИ/Yandex AI Studio/Bot TG")
CHANNEL_ID = os.getenv("CHANNEL_ID", "")

DISK_API = "https://cloud-api.yandex.net/v1/disk"

bot: Bot = None  # noqa: N816 — инициализируется в main()


# ---------------- Хранилище ----------------

def _default_store() -> dict:
    return {
        "settings": {},
        "prompts": [],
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
        store.setdefault("prompts", [])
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
    s = STORE["settings"].setdefault(str(user_id), {"aspect": "1:1", "quality": "std", "runs": 1})
    s.setdefault("aspect", "1:1")
    s.setdefault("quality", "std")
    s.setdefault("runs", 1)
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
    return f"{s['aspect']} ({ASPECT_LABELS[s['aspect']]}) · {QUALITY_LABELS[s['quality']]} → {compute_size(s['aspect'], s['quality'])} · прогоны ×{s['runs']}"


# ---------------- Клавиатуры меню ----------------

def kb_root() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Старт | Перезапуск", callback_data="restart")],
            [
                InlineKeyboardButton(text="📐 Аспект", callback_data="aspect"),
                InlineKeyboardButton(text="🖼 Качество / разрешение", callback_data="quality"),
            ],
            [InlineKeyboardButton(text="⚡ Прогоны (сколько картинок за промт)", callback_data="runs")],
            [
                InlineKeyboardButton(text="📝 Промты", callback_data="prompts"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="stats"),
            ],
            [InlineKeyboardButton(text="📖 Инструкция — как написать промт", callback_data="instruct")],
            [InlineKeyboardButton(text="🎬 Оживить арт", callback_data="animate")],
            [InlineKeyboardButton(text="⚙️ Техническое", callback_data="tech")],
            [InlineKeyboardButton(text="ℹ️ Справка", callback_data="help")],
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


def kb_runs() -> InlineKeyboardMarkup:
    """Выбор числа прогонов по умолчанию — как выпадашка прогонов в webui."""
    rows = []
    for chunk in ((1, 2, 3, 4), (5, 6, 12), (18, 24)):
        rows.append([
            InlineKeyboardButton(text=f"×{n} · ≈{round(n * PRICE_PER_RUN)} ₽", callback_data=f"runs:{n}")
            for n in chunk
        ])
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="← Назад", callback_data="menu")]])


def kb_tech(uid: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="🐙 Репозиторий на GitHub", url=URL_REPO)]]
    if not OWNER_ID or str(uid) == OWNER_ID:
        rows.insert(0, [InlineKeyboardButton(text="💳 Биллинг Яндекса (владелец)", url=URL_BILLING)])
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


ANIMATE_TEXT = (
    "🎬 Оживить арт — через API видеогенерации нет, но она есть у Яндекса:\n\n"
    "❗ Обрати внимание:\n"
    "• Шедеврум — оживление видео только с подпиской «Шедеврум Pro»\n"
    "• Алиса AI — бесплатно, но в SD-качестве; для HD нужна подписка «Алиса Плюс»\n"
    "• Yandex AI (Yazeki) — нужно установить приложение; подписки не нужны, только аккаунт Яндекс\n\n"
    "Выбирай кнопку ниже."
)


def kb_animate() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Yandex AI (Yazeki)", url=URL_YANDEX_AI)],
            [
                InlineKeyboardButton(text="🎨 Шедеврум [веб-версия]", url=URL_SHEDEV_RUM),
                InlineKeyboardButton(text="📱 Шедеврум [приложение]", url=URL_SHEDEV_RUM),
            ],
            [
                InlineKeyboardButton(text="🛠 Алиса AI [веб-версия]", url=URL_AISTUDIO),
                InlineKeyboardButton(text="📱 Алиса AI [приложение]", url=URL_AISTUDIO),
            ],
            [
                InlineKeyboardButton(text="🌐 Яндекс Браузер с Алисой", url=URL_BROWSER),
                InlineKeyboardButton(text="📱 Яндекс с Алисой", url=URL_YA),
            ],
            [
                InlineKeyboardButton(text="🚀 Яндекс Старт [приложение]", url=URL_YA),
            ],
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
    "• /prompts — список сохранённых промтов: сгенерить заново,\n"
    "  изменить текст или удалить.\n"
    "• ⭐ Сохранить промт — кнопка под свежей картинкой: один тап —\n"
    "  промт попадает в 📝 Промты.\n"
    "• ⚡ Серия — N прогонов одним промтом (1/2/3/4/5/6/12/18/24):\n"
    "  кнопка под свежей картинкой или в карточке промта; каждая картинка\n"
    "  уходит в чат и на Диск, оплата за каждый прогон (~2,23 ₽).\n"
    "• ⚡ Прогоны в меню — сколько картинок делает один промт\n"
    "  по умолчанию (как выпадашка в конструкторе).\n"
    "• /models — чек моделей каталога (бесплатно) + сколько\n"
    "  генераций ещё доступно (оценка по гранту).\n"
    "• ⚙️ Техническое — биллинг (для владельца) и репозиторий бота.\n"
    "• 📖 Инструкция — как писать промты, чтобы получать то, что хочешь.\n"
    "• 🎬 Оживить картинку — через API недоступно: видеогенерация есть\n"
    "  в Алисе AI Студии, Шедевруме и Yandex AI (кнопка ведёт к ним).\n\n"
    "Официальные размеры Images API: 1024×1024, 1536×1024, 1024×1536.\n"
    "Нестандартные размеры (например, 2K) — эксперимент: если Яндекс их не примет,\n"
    "покажу его ответ дословно."
)


START_TEXT = (
    "Привет! Это личный арт-бот (Alice AI ART).\n"
    "Просто пришли промт — верну картинку.\n\n"
    "Меню — под сообщением, справка — /help."
)


INSTRUCT_TEXT = (
    "📖 Как написать промт\n\n"
    "Бот понимает обычные человеческие фразы — пиши как есть.\n"
    "Хороший промт = конкретика вместо абстракций.\n\n"
    "Структура: кто/что → что делает → где и окружение → стиль → свет и настроение.\n\n"
    "Примеры:\n"
    "• «космонавт пьёт чай у костра на Марсе, тёплый свет, кинематографично»\n"
    "• «рыжий кот в свитере на подоконнике, зимний вечер за окном, живопись маслом»\n\n"
    "Приёмы:\n"
    "• Стиль: «акварель», «неон», «стимпанк», «мультяшный 3D», «фотореализм».\n"
    "• Ракурс: «крупный план», «вид сверху», «портрет крупно».\n"
    "• Чем конкретнее сцена — тем точнее результат; абстракции вроде «красиво» не работают.\n\n"
    "Технично:\n"
    "• Промт до 480 символов — длиннее обрежу.\n"
    "• Префикс задаёт аспект одного промта: «16:9 …», «9:16 …» и т.д.\n"
    "• Настройки и статистика — /menu."
)


TECH_TEXT = (
    "⚙️ Техническое\n\n"
    "• 💳 Биллинг Яндекса — баланс и расходы облака (для владельца бота).\n"
    "• 🐙 Репозиторий — исходный код этого бота на GitHub."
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
        "",
        f"Потрачено ботом: ≈{st['total'] * PRICE_PER_RUN:.2f} ₽",
        f"Остаток гранта (оценка): ≈{max(0.0, GRANT_LEFT - st['total'] * PRICE_PER_RUN):.2f} ₽"
        f" ≈ {int(max(0.0, GRANT_LEFT - st['total'] * PRICE_PER_RUN) // PRICE_PER_RUN)} прогонов",
    ]
    src = st.get("sources") or {}
    saved = src.get("saved", 0)
    series = src.get("series", 0)
    repeats = saved + series
    if repeats:
        lines.append(f"Повторных генераций: {repeats} (из промтов: {saved}, серией: {series})")
    if st["recent"]:
        lines += ["", "Последние промты:"]
        for item in st["recent"][-5:][::-1]:
            lines.append(f"• [{item.get('ts', '?')[:16]}] {item.get('prompt', '')[:80]}")
    return "\n".join(lines)


def budget_text() -> str:
    """Оценка: сколько генераций ещё можно сделать на остаток гранта."""
    st = STORE["stats"]
    spent = st["total"] * PRICE_PER_RUN
    left = max(0.0, GRANT_LEFT - spent)
    return (
        "💰 Генерации (грубая оценка)\n\n"
        f"Прогонов в боте: {st['total']} ≈ {spent:.2f} ₽\n"
        f"Грант каталога: ≈{GRANT_LEFT:.0f} ₽ (замер 26.12)\n"
        f"Остаток: ≈{left:.2f} ₽ ≈ {int(left // PRICE_PER_RUN)} прогонов\n\n"
        "Точный баланс — 💳 Биллинг (⚙️ Техническое): статистика учитывает только генерации этого бота."
    )


def bump_stats(success: bool, quality: str, prompt: str, source: str = "fresh") -> None:
    """source: fresh — свежий промт, saved — из сохранённых, series — серия."""
    st = STORE["stats"]
    src = st.setdefault("sources", {})
    src.setdefault(source, 0)
    if success:
        st["total"] += 1
        src[source] += 1
        today = dt.date.today().isoformat()
        st["by_date"][today] = st["by_date"].get(today, 0) + 1
        st["by_quality"][quality] = st["by_quality"].get(quality, 0) + 1
        st["recent"].append({"ts": dt.datetime.now().isoformat(timespec="seconds"), "prompt": prompt})
        st["recent"] = st["recent"][-10:]
    else:
        st["failures"] += 1
    _save_store(STORE)


# ---------------- Менеджер промтов ----------------

MAX_PROMPTS = 1000        # потолок списка промтов (личный бот, без вытеснения)
PAGE_SIZE = 8             # промтов на страницу списка

# in-memory состояния (не переживают рестарт — это ок для личного бота)
PENDING_SAVE: dict = {}   # uid -> {"mid": id фото с кнопкой, "prompt": текст}
PENDING_EDIT: dict = {}   # uid -> id промта в режиме правки текста

# Серия прогонов: N картинок одним промтом (выбор 1/2/3/4/5/6/12/18/24)
SERIES_RUNS = (1, 2, 3, 4, 5, 6, 12, 18, 24)
PRICE_PER_RUN = 2.23      # ₽ за прогон (тариф aliceai-image-art-3.0)
PENDING_SERIES: dict = {}  # uid -> {"prompt", "aspect", "quality", "n"}


def prompts_list() -> list:
    return STORE.setdefault("prompts", [])


def find_prompt(pid: str):
    for p in prompts_list():
        if p.get("id") == pid:
            return p
    return None


def prompt_name(text: str) -> str:
    return " ".join(text.split())[:30] or "промт"


def save_prompt(text: str):
    """Сохранить промт. Возвращает (entry, existed). entry=None — лимит переполнен."""
    text = " ".join(text.split())
    pid = hashlib.md5(text.encode("utf-8")).hexdigest()[:8]
    for p in prompts_list():
        if p.get("id") == pid:
            p["uses"] = p.get("uses", 0) + 1
            _save_store(STORE)
            return p, True
    if len(prompts_list()) >= MAX_PROMPTS:
        return None, False
    entry = {
        "id": pid,
        "name": prompt_name(text),
        "text": text,
        "uses": 0,
        "created": dt.datetime.now().isoformat(timespec="seconds"),
    }
    prompts_list().append(entry)
    _save_store(STORE)
    return entry, False


def prompts_view_text(page: int = 0) -> str:
    plist = prompts_list()
    if not plist:
        return (
            "📝 Промты\n\n"
            "Пока пусто. Сгенерируй картинку и нажми «⭐ Сохранить промт» "
            "под фото — промт ляжет сюда.\n\n"
            f"Лимит списка: {MAX_PROMPTS}."
        )
    return (
        f"📝 Промты ({len(plist)}/{MAX_PROMPTS}) — стр. {page + 1}\n\n"
        "Нажми на промт — покажу текст и действия."
    )


def prompt_detail_text(p: dict) -> str:
    return (
        f"⭐ {p['name']}\n\n"
        f"{p['text']}\n\n"
        f"Использований: {p.get('uses', 0)} · создан: {p.get('created', '?')[:16]}"
    )


def kb_prompts(page: int = 0) -> InlineKeyboardMarkup:
    plist = prompts_list()
    rows = []
    start = page * PAGE_SIZE
    for p in plist[start:start + PAGE_SIZE]:
        rows.append([InlineKeyboardButton(
            text=f"⭐ {p['name']} ×{p.get('uses', 0)}",
            callback_data=f"pdetail:{p['id']}",
        )])
    total_pages = max(1, (len(plist) + PAGE_SIZE - 1) // PAGE_SIZE)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="←", callback_data=f"prompts:page:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if (page + 1) * PAGE_SIZE < len(plist):
        nav.append(InlineKeyboardButton(text="→", callback_data=f"prompts:page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_prompt_detail(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎨 Сгенерить", callback_data=f"pgen:{pid}"),
                InlineKeyboardButton(text="⚡ Серия", callback_data=f"seri:src:{pid}"),
            ],
            [InlineKeyboardButton(text="✏️ Изменить", callback_data=f"pedit:{pid}"),
             InlineKeyboardButton(text="🗑 Удалить", callback_data=f"pdel:{pid}")],
            [InlineKeyboardButton(text="← К списку промтов", callback_data="prompts")],
        ]
    )


def kb_series() -> InlineKeyboardMarkup:
    rows = []
    for chunk in ((1, 2, 3, 4), (5, 6, 12), (18, 24)):
        rows.append([InlineKeyboardButton(text=f"×{n}", callback_data=f"seri:run:{n}") for n in chunk])
    rows.append([InlineKeyboardButton(text="← Отмена", callback_data="seri:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------- Бэкап: Яндекс Диск + канал ----------------

async def disk_call(session: aiohttp.ClientSession, method: str, url: str, **kw):
    headers = kw.pop("headers", {})
    headers["Authorization"] = f"OAuth {DISK_TOKEN}"
    return await session.request(method, url, headers=headers, **kw)


async def disk_ensure_dir(session: aiohttp.ClientSession, path: str) -> None:
    """Создаёт вложенные папки (идемпотентно: 409 = уже есть — не ошибка)."""
    parts = []
    for seg in path.strip("/").split("/"):
        parts.append(seg)
        p = "/".join(parts)
        async with await disk_call(session, "PUT", f"{DISK_API}/resources", params={"path": f"disk:/{p}"}) as resp:
            if resp.status not in (201, 409):
                detail = await resp.text()
                raise RuntimeError(f"mkdir {p}: {resp.status} {detail[:200]}")


async def disk_upload_bytes(session: aiohttp.ClientSession, path: str, data: bytes) -> None:
    """Загрузка байтов: получить upload-URL с Диска, затем PUT на него."""
    async with await disk_call(session, "GET", f"{DISK_API}/resources/upload", params={"path": f"disk:/{path}", "overwrite": "true"}) as resp:
        if resp.status != 200:
            detail = await resp.text()
            raise RuntimeError(f"upload-url {path}: {resp.status} {detail[:200]}")
        href = (await resp.json())["href"]
    async with session.put(href, data=data) as r:
        if r.status not in (200, 201):
            raise RuntimeError(f"upload {path}: {r.status} {(await r.text())[:200]}")


async def disk_read_text(session: aiohttp.ClientSession, path: str) -> str:
    """Чтение файла по публичному пути (404 = файла нет, вернём пусто)."""
    async with await disk_call(session, "GET", f"{DISK_API}/resources/download", params={"path": f"disk:/{path}"}) as resp:
        if resp.status == 404:
            return ""
        if resp.status != 200:
            raise RuntimeError(f"download-url {path}: {resp.status}")
        href = (await resp.json())["href"]
    async with session.get(href) as r:
        if r.status == 404:
            return ""
        if r.status != 200:
            raise RuntimeError(f"download {path}: {r.status}")
        return await r.text()


def disk_art_filename(ts_iso: str, img: bytes) -> str:
    h = hashlib.md5(img).hexdigest()[:8]
    stamp = ts_iso.replace("-", "").replace(":", "")
    return f"{stamp}-{h}.jpg"


async def backup_art(img: bytes, meta: dict) -> None:
    """Полный бэкап одной генерации: Диск + канал. Ошибки не ломают бота."""
    try:
        day = meta["ts"][:10]
        fname = disk_art_filename(meta["ts"], img)
        base = f"{DISK_ROOT}/{day}"
        json_line = json.dumps({**meta, "file": f"{day}/{fname}"}, ensure_ascii=False)

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
            if DISK_ENABLED and DISK_TOKEN:
                await disk_ensure_dir(session, DISK_ROOT)
                await disk_ensure_dir(session, base)
                await disk_upload_bytes(session, f"{base}/{fname}", img)
                meta_file = f"{base}/{fname[:-4]}.json"
                await disk_upload_bytes(session, meta_file, json.dumps(meta, ensure_ascii=False).encode("utf-8"))
                cur = await disk_read_text(session, f"{DISK_ROOT}/index.jsonl")
                await disk_upload_bytes(session, f"{DISK_ROOT}/index.jsonl", (cur + json_line + "\n").encode("utf-8"))
                log.info("Бэкап на Диск ок: %s/%s", day, fname)

            if CHANNEL_ID:
                caption = f"{meta.get('prompt', '')[:900]}\n\n{meta.get('model')} · {meta.get('size')} · {meta.get('aspect')} · {meta.get('quality')}"
                await bot.send_photo(CHANNEL_ID, BufferedInputFile(img, filename=fname), caption=caption)
                log.info("Пост в канал ок: %s", fname)
    except Exception:
        log.exception("Ошибка бэкапа (пропускаю — генерация не страдает)")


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


async def generate_and_send(
    message: Message,
    prompt: str,
    aspect: str,
    quality: str,
    status_message: Message | None = None,
    from_saved: bool = False,
    user=None,
) -> None:
    """Генерация + отправка фото + бэкап. Общая для промта из чата и из сохранённых."""
    u = user or message.from_user
    truncated = False
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT]
        truncated = True

    size = compute_size(aspect, quality)
    log.info("Промт от %s (%s@%s): %s", u.id, aspect, quality, prompt[:80])
    await bot.send_chat_action(message.chat.id, "upload_photo")
    if status_message is not None:
        status = status_message
        try:
            await status.edit_text(f"Рисую {size}…")
        except Exception:
            pass
    else:
        status = await message.answer(f"Рисую {size}…")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as session:
            img = await generate_image(session, prompt, size)
        bump_stats(True, quality, prompt, source="saved" if from_saved else "fresh")
    except Exception as e:  # noqa: BLE001
        log.exception("Ошибка генерации")
        bump_stats(False, quality, prompt, source="saved" if from_saved else "fresh")
        try:
            await status.edit_text(f"Не вышло: {e}")
        except Exception:
            await message.answer(f"Не вышло: {e}")
        return

    caption = f"промт: {prompt[:200]}"
    if from_saved:
        caption = f"🎨 из промтов · {caption}"
    kb = None if from_saved else InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Сохранить промт", callback_data="psave")],
            [InlineKeyboardButton(text="⚡ Серия прогонов", callback_data="seri:src:photo")],
        ]
    )
    photo = await message.answer_photo(
        BufferedInputFile(img, filename="art.jpg"),
        caption=caption,
        reply_markup=kb,
    )
    try:
        await status.delete()
    except Exception:
        pass
    if truncated:
        await message.answer("Промт длиннее 480 символов — обрезал до лимита API.")

    meta = {
        "ts": dt.datetime.now().isoformat(timespec="seconds"),
        "user_id": u.id,
        "username": u.username or "",
        "prompt": prompt,
        "model": YANDEX_MODEL,
        "size": size,
        "aspect": aspect,
        "quality": quality,
    }
    await backup_art(img, meta)

    if not from_saved:
        PENDING_SAVE[u.id] = {"mid": photo.message_id, "prompt": prompt}


async def series_run(message: Message, spec: dict, user=None) -> None:
    """Серия прогонов одного промта: N картинок подряд, каждая в чат и на Диск."""
    u = user or message.from_user
    prompt, aspect, quality, n = spec["prompt"], spec["aspect"], spec["quality"], spec["n"]
    if len(prompt) > MAX_PROMPT:
        prompt = prompt[:MAX_PROMPT]
    size = compute_size(aspect, quality)
    status = await message.answer(f"⚡ Серия ×{n} — стартую")
    ok = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as session:
        for i in range(1, n + 1):
            try:
                await status.edit_text(f"⚡ Прогон {i}/{n} — рисую {size}…")
            except Exception:
                pass
            try:
                img = await generate_image(session, prompt, size)
            except Exception as e:  # noqa: BLE001
                log.exception("Ошибка серии, прогон %s/%s", i, n)
                bump_stats(False, quality, prompt, source="series")
                try:
                    await status.edit_text(f"⚡ Прогон {i}/{n} не вышел: {e}\nСерия остановлена. Готово: {ok}/{n}.")
                except Exception:
                    await message.answer(f"Прогон {i}/{n} не вышел: {e}. Готово: {ok}/{n}.")
                return
            bump_stats(True, quality, prompt, source="series")
            ok += 1
            try:
                await bot.send_chat_action(message.chat.id, "upload_photo")
            except Exception:
                pass
            await message.answer_photo(
                BufferedInputFile(img, filename=f"art_{i}.jpg"),
                caption=f"⚡ серия {i}/{n} · промт: {prompt[:180]}",
            )
            meta = {
                "ts": dt.datetime.now().isoformat(timespec="seconds"),
                "user_id": u.id,
                "username": u.username or "",
                "prompt": prompt,
                "model": YANDEX_MODEL,
                "size": size,
                "aspect": aspect,
                "quality": quality,
                "series": f"{i}/{n}",
            }
            await backup_art(img, meta)
    try:
        await status.edit_text(f"✅ Серия ×{n}: {ok} картинок готово, все с промтами на Диске.")
    except Exception:
        pass


async def on_prompt(message: Message) -> None:
    uid = message.from_user.id
    text = message.text.strip()

    # Ожидаем новый текст промта после «✏️ Изменить»
    if uid in PENDING_EDIT:
        pid = PENDING_EDIT.pop(uid)
        if text.startswith("/"):
            await message.answer("Правку отменил. Неизвестная команда — попробуй /menu")
            return
        p = find_prompt(pid)
        if p is None:
            await message.answer("Промт уже удалён. /prompts — список промтов.")
            return
        new_text = text[:MAX_PROMPT]
        p["text"] = new_text
        p["name"] = prompt_name(new_text)
        _save_store(STORE)
        await message.answer("✅ Промт обновлён.", reply_markup=kb_prompt_detail(pid))
        return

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

    if s["runs"] > 1:
        await series_run(message, {"prompt": prompt, "aspect": aspect, "quality": s["quality"], "n": s["runs"]})
    else:
        await generate_and_send(message, prompt, aspect, s["quality"])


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


def parse_models_payload(data) -> list:
    """Парсит ответ GET /v1/models: {"data": [{"id": ...}]} или список строк."""
    items = data.get("data") if isinstance(data, dict) else data
    ids = []
    if not isinstance(items, list):
        return ids
    for it in items:
        if isinstance(it, dict) and it.get("id"):
            ids.append(str(it["id"]))
        elif isinstance(it, str):
            ids.append(it)
    return ids


def _split_models(ids: list) -> tuple:
    art = [i for i in ids if "art" in i]
    other = [i for i in ids if i not in art]
    return art, other


async def cmd_models(message: Message) -> None:
    status = await message.answer("Проверяю модели…")
    headers = {"Authorization": f"Api-Key {YANDEX_API_KEY}"}
    art_lines, other_lines, error = [], [], None

    # 1) Бесплатный путь: список моделей каталога через GET /v1/models
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
        try:
            async with session.get(MODELS_URL, headers=headers) as resp:
                if resp.status == 200:
                    try:
                        art_lines, other_lines = _split_models(parse_models_payload(await resp.json()))
                    except Exception:
                        error = "неожиданный формат ответа"
                else:
                    error = f"HTTP {resp.status}: {(await resp.text())[:200]}"
        except Exception as e:  # noqa: BLE001
            error = f"сеть/таймаут: {e}"

    lines = ["🧪 Доступные модели:", ""]
    if art_lines or other_lines:
        if art_lines:
            lines.append("Генерация изображений (art://):")
            for i in art_lines:
                lines.append(f"[OK] {i}{' ← активная в боте' if i == YANDEX_MODEL else ''}")
        if other_lines:
            lines += ["", "Прочие модели каталога:"]
            for i in other_lines:
                lines.append(f"[-] {i}")
        lines += ["", "Проверка бесплатная: список моделей без генерации."]
    else:
        # 2) Fallback: probe-проверка имён с пустым промтом (денег не тратит)
        lines += [f"Список моделей недоступен ({error or 'пусто'}).", "", "Fallback — probe-проверка имён (промт пустой, денег не тратит):", ""]
        headers2 = {"Authorization": f"Api-Key {YANDEX_API_KEY}", "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            for model in MODEL_CANDIDATES:
                body = {"model": f"art://{FOLDER_ID}/{model}", "prompt": "", "size": "1024x1024"}
                try:
                    async with session.post(IMAGES_URL, json=body, headers=headers2) as resp:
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
    lines += ["", f"Активная в боте: {YANDEX_MODEL}", "", budget_text()]
    await status.edit_text("\n".join(lines))


# ---------------- Меню и колбэки ----------------

async def cmd_start(message: Message) -> None:
    await message.answer(START_TEXT, reply_markup=kb_root())


async def cmd_menu(message: Message) -> None:
    await message.answer(f"🎛 Главное меню\n\nТекущие настройки: {fmt_settings(message.from_user.id)}", reply_markup=kb_root())


async def cmd_stat(message: Message) -> None:
    await message.answer(stats_text())


async def cmd_prompts(message: Message) -> None:
    await message.answer(prompts_view_text(0), reply_markup=kb_prompts(0))


async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


async def on_callback(query: CallbackQuery) -> None:
    data = query.data or ""
    uid = query.from_user.id
    text, kb = None, None

    if data == "menu":
        text = f"🎛 Главное меню\n\nТекущие настройки: {fmt_settings(uid)}"
        kb = kb_root()
    elif data == "restart":
        try:
            await query.message.edit_text("🔄 Перезапустил — свежее меню пришлю отдельным сообщением.")
        except Exception:
            pass
        await bot.send_message(query.message.chat.id, START_TEXT, reply_markup=kb_root())
        await query.answer()
        return
    elif data == "instruct":
        text = INSTRUCT_TEXT
        kb = kb_back()
    elif data == "tech":
        text = TECH_TEXT
        kb = kb_tech(uid)
    elif data == "aspect":
        text = f"📐 Выбери аспект.\nСейчас: {get_settings(uid)['aspect']}"
        kb = kb_aspects()
    elif data == "quality":
        text = f"🖼 Выбери качество (разрешение).\nСейчас: {QUALITY_LABELS[get_settings(uid)['quality']]}"
        kb = kb_quality()
    elif data == "runs":
        s = get_settings(uid)
        text = (
            "⚡ Сколько картинок делать за один промт?\n\n"
            f"Сейчас: ×{s['runs']}.\n"
            "Каждый прогон ≈ 2,23 ₽; все картинки уходят в чат и на Диск.\n\n"
            "×1 — обычный режим; больше — серия автоматом."
        )
        kb = kb_runs()
    elif data.startswith("runs:"):
        try:
            n = int(data.rsplit(":", 1)[1])
        except ValueError:
            n = 0
        if n in SERIES_RUNS:
            s = get_settings(uid)
            s["runs"] = n
            _save_store(STORE)
            text = f"✅ Прогоны по умолчанию: ×{n}."
            kb = kb_root()
    elif data == "stats":
        text = stats_text()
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
    elif data == "prompts" or data.startswith("prompts:page:"):
        page = 0
        if data.startswith("prompts:page:"):
            try:
                page = max(0, int(data.rsplit(":", 1)[1]))
            except ValueError:
                page = 0
        text = prompts_view_text(page)
        kb = kb_prompts(page)
    elif data == "noop":
        await query.answer()
        return
    elif data == "psave":
        st = PENDING_SAVE.get(uid)
        if not st or st.get("mid") != query.message.message_id:
            await query.answer("Кнопка устарела — сохрани под свежей картинкой")
            return
        entry, existed = save_prompt(st["prompt"])
        if entry is None:
            await query.answer(f"Лимит {MAX_PROMPTS} промтов — список переполнен", show_alert=True)
            return
        if existed:
            await query.answer(f"Уже в промтах — счётчик: ×{entry['uses']}")
        else:
            await query.answer(f"Сохранено: {entry['name']}")
        return
    elif data.startswith("pdetail:"):
        pid = data.split(":", 1)[1]
        p = find_prompt(pid)
        if p is None:
            text = "Этот промт уже удалён."
            kb = kb_prompts(0)
        else:
            text = prompt_detail_text(p)
            kb = kb_prompt_detail(pid)
    elif data.startswith("pgen:"):
        pid = data.split(":", 1)[1]
        p = find_prompt(pid)
        if p is None:
            await query.answer("Промт уже удалён")
            return
        s = get_settings(uid)
        p["uses"] = p.get("uses", 0) + 1
        _save_store(STORE)
        await query.answer()
        await generate_and_send(
            query.message, p["text"], s["aspect"], s["quality"],
            status_message=query.message, from_saved=True, user=query.from_user,
        )
        return
    elif data.startswith("pedit:"):
        pid = data.split(":", 1)[1]
        p = find_prompt(pid)
        if p is None:
            await query.answer("Промт уже удалён")
            return
        PENDING_EDIT[uid] = pid
        edit_msg = "✏️ Пришли новый текст промта (до 480 символов). Любая команда — отмена."
        try:
            await query.message.edit_text(edit_msg, reply_markup=kb_back())
        except Exception:
            await query.message.answer(edit_msg, reply_markup=kb_back())
        await query.answer()
        return
    elif data.startswith("pdel:"):
        pid = data.split(":", 1)[1]
        plist = prompts_list()
        for i, p in enumerate(plist):
            if p.get("id") == pid:
                plist.pop(i)
                _save_store(STORE)
                PENDING_EDIT.pop(uid, None)
                break
        await query.answer("Удалено")
        text = prompts_view_text(0)
        kb = kb_prompts(0)
    elif data == "seri:cancel":
        PENDING_SERIES.pop(uid, None)
        text = "Серию отменил."
        kb = kb_root()
    elif data.startswith("seri:src:"):
        source = data.split(":", 2)[2]
        if source == "photo":
            st = PENDING_SAVE.get(uid)
            if not st or st.get("mid") != query.message.message_id:
                await query.answer("Кнопка устарела — серия работает под свежей картинкой")
                return
            prompt = st["prompt"]
        else:
            p = find_prompt(source)
            if p is None:
                await query.answer("Промт уже удалён")
                return
            prompt = p["text"]
        s = get_settings(uid)
        PENDING_SERIES[uid] = {"prompt": prompt, "aspect": s["aspect"], "quality": s["quality"]}
        text = f"⚡ Серия — сколько прогонов одним промтом?\n\nПромт: {prompt[:120]}"
        kb = kb_series()
    elif data.startswith("seri:run:"):
        try:
            n = int(data.rsplit(":", 1)[1])
        except ValueError:
            n = 0
        if n not in SERIES_RUNS:
            await query.answer()
            return
        spec = PENDING_SERIES.get(uid)
        if not spec:
            await query.answer("Сессия устарела — выбери промт заново")
            return
        spec["n"] = n
        cost = round(n * PRICE_PER_RUN)
        text = f"⚡ Серия ×{n} — примерно {cost} ₽.\n\nЗапускаем?"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Погнали", callback_data=f"seri:go:{n}")],
                [InlineKeyboardButton(text="← Отмена", callback_data="seri:cancel")],
            ]
        )
    elif data.startswith("seri:go:"):
        try:
            n = int(data.rsplit(":", 1)[1])
        except ValueError:
            n = 0
        spec = PENDING_SERIES.pop(uid, None)
        if not spec or n not in SERIES_RUNS or spec.get("n") != n:
            await query.answer("Сессия устарела — начни серию заново")
            return
        spec["n"] = n
        await query.answer()
        await series_run(query.message, spec, user=query.from_user)
        return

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
    dp.message.register(cmd_prompts, Command("prompts"))
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_models, Command("models"))
    dp.callback_query.register(on_callback, F.data)
    dp.message.register(on_prompt, F.text)
    log.info("Бот запущен")
    asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
