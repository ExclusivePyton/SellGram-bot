import asyncio
import copy
import html
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import EditMessageText, SendMessage
from aiogram.filters import Command, CommandStart, Filter, StateFilter, or_f
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

# ====================== НАСТРОЙКИ ======================
# Лучше задавать токен через переменную окружения BOT_TOKEN,
# а не хранить в коде.
BOT_TOKEN = os.getenv("BOT_TOKEN", "1780244910:3w76BfhKvSndL_bnKWL8M3SZNLXQfZFWELE")
ADMIN_IDS = [1780244725]
ADMIN_USERNAME = "IMPERATOR"
SUPPORT_USERNAME = "IMPERATOR"

MAX_SELL_GRAM = Decimal("1000000")   # защита от абсурдных чисел

# Обязательная подписка. Бот должен быть АДМИНИСТРАТОРОМ этого канала,
# иначе он не сможет проверять подписчиков.
SUB_REQUIRED = True
REQUIRED_CHANNEL = "@ExclusiveNFT"
# Необязательно: прямая ссылка на канал В ФОРМАТЕ, который открывается в NyxGram.
# Если указать, под названием канала появится кликабельная строка «Перейти в канал».
CHANNEL_LINK = ""
SUB_CACHE_TTL = 5   # сек: проверка подписки при каждом действии (кэш только от повторных запросов подряд)

# Свои (премиум) эмодзи. Формат:  "обычный эмодзи": "ID кастомного эмодзи",
# Бот сам заменит указанный эмодзи во ВСЕХ своих сообщениях на премиум-версию.
# ID можно узнать так: админ отправляет боту сообщение с нужным премиум-эмодзи —
# бот ответит готовой строкой для вставки сюда.
CUSTOM_EMOJI = {
    # "💎": "5368324170671202286",
    # "⭐": "5368324170671202287",
}

USER_REVIEWS_PER_PAGE = 10
DONATE_MIN = 1   # минимум 1 ⭐ (меньше платёж невозможен)
ADMIN_REVIEWS_PER_PAGE = 6
# =======================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("bot")

DATA_FILE = Path("data.json")
LINE = "━━━━━━━━━━━━━━━━━━"

DEFAULT_DATA = {
    "stars_per_gram": "15.5",
    "min_sell": "1",
    "packages": {
        "buy_1":   {"gram": "1",   "stars": 16},
        "buy_5":   {"gram": "5",   "stars": 78},
        "buy_10":  {"gram": "10",  "stars": 155},
        "buy_50":  {"gram": "50",  "stars": 760},
        "buy_100": {"gram": "100", "stars": 1500},
    },
    "apps": [],
    "reviews": [],
    "waiting_review": {},   # user_id -> app_id
    "waiting_wallet": {},   # user_id -> {gram, stars} (оплатил, ждём кошелёк)
    "bank_gram": "0",       # сколько Gram доступно для ПОКУПКИ клиентами
    "bank_stars": 0,        # сколько звёзд доступно для ВЫПЛАТ за продажу
    "users": {},            # все, кто писал боту (для рассылки)
    "donations": [],        # пожертвования (для топа)
    "pending_donates": {},  # выставленные, но неоплаченные счета на пожертвование
    "sell_promo": {"active": False, "rate": "", "note": ""},   # акция на скупку
    "pending_buys": {},     # payload -> {user_id, gram, stars, ...}
}

session = AiohttpSession(api=TelegramAPIServer.from_base("https://nyxgram.new.tg"))
bot = Bot(
    token=BOT_TOKEN,
    session=session,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()
router = Router()
dp.include_router(router)

_TAG_RE = re.compile(r"(<[^>]*>)")
_ce_pattern = None


def apply_custom_emoji(text: str) -> str:
    """Заменяет обычные эмодзи из CUSTOM_EMOJI на <tg-emoji> (вне тегов)."""
    global _ce_pattern
    if not CUSTOM_EMOJI or not text:
        return text
    if _ce_pattern is None:
        keys = sorted(CUSTOM_EMOJI, key=len, reverse=True)
        _ce_pattern = re.compile("|".join(re.escape(k) for k in keys))
    out, inside = [], False
    for part in _TAG_RE.split(text):
        if part.startswith("<") and part.endswith(">"):
            low = part.lower()
            if low.startswith("<tg-emoji"):
                inside = True
            elif low.startswith("</tg-emoji"):
                inside = False
            out.append(part)
        elif inside:
            out.append(part)
        else:
            out.append(_ce_pattern.sub(
                lambda m: f'<tg-emoji emoji-id="{CUSTOM_EMOJI[m.group(0)]}">{m.group(0)}</tg-emoji>',
                part
            ))
    return "".join(out)


class CustomEmojiMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        if CUSTOM_EMOJI:
            try:
                if isinstance(method, (SendMessage, EditMessageText)) and isinstance(method.text, str):
                    method.text = apply_custom_emoji(method.text)
            except Exception:
                logger.exception("Ошибка подстановки кастомных эмодзи")
        return await make_request(bot, method)


try:
    bot.session.middleware(CustomEmojiMiddleware())
except Exception as _e:
    logger.warning("Не удалось подключить кастомные эмодзи: %s", _e)


def save(d):
    # Атомарная запись: если бот упадёт посреди записи, data.json не повредится
    tmp = DATA_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DATA_FILE)


def load():
    loaded = None
    if DATA_FILE.exists():
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception as e:
            logger.error("Не удалось прочитать data.json: %s", e)
            # сохраняем битый файл, чтобы не потерять данные
            try:
                os.replace(DATA_FILE, DATA_FILE.with_suffix(".broken"))
            except Exception:
                pass
    if not isinstance(loaded, dict):
        loaded = {}
    # добавляем недостающие ключи (для старых data.json)
    for k, v in DEFAULT_DATA.items():
        if k not in loaded:
            loaded[k] = copy.deepcopy(v)
    save(loaded)
    return loaded


data = load()


def _migrate_reviews():
    """Старые отзывы могли быть без id (или с битым id) — из-за этого их нельзя было удалить."""
    changed = False
    used = set()
    for r in data.get("reviews", []):
        rid = str(r.get("id") or "")
        if not rid or "_" in rid or rid in used:
            rid = uuid.uuid4().hex[:8]
        if r.get("id") != rid:
            r["id"] = rid
            changed = True
        used.add(rid)
    if changed:
        save(data)


_migrate_reviews()


def _migrate_users():
    """Добавляем в базу рассылки тех, кто уже есть в заявках и отзывах."""
    users = data.setdefault("users", {})
    changed = False
    for src in (data.get("apps", []), data.get("reviews", [])):
        for x in src:
            uid = x.get("user_id")
            if uid and str(uid) not in users:
                users[str(uid)] = {
                    "name": x.get("name", ""),
                    "username": x.get("username", ""),
                    "joined": x.get("date", ""),
                }
                changed = True
    if changed:
        save(data)


_migrate_users()


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def esc(v) -> str:
    """Экранирование пользовательского текста для HTML parse mode."""
    return html.escape(str(v if v is not None else ""))


def bank_gram() -> Decimal:
    try:
        return max(Decimal(str(data.get("bank_gram", "0"))), Decimal(0))
    except Exception:
        return Decimal(0)


def bank_stars() -> int:
    try:
        return max(int(data.get("bank_stars", 0)), 0)
    except Exception:
        return 0


def fmt_gram(x) -> str:
    x = Decimal(str(x))
    return format(x.normalize(), "f") if x != 0 else "0"


def max_sell_gram() -> Decimal:
    """Максимум Gram, который можно принять сейчас (по звёздам в банке)."""
    try:
        rate = sell_rate()
        if rate <= 0:
            return Decimal(0)
        return (Decimal(bank_stars()) / rate).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    except Exception:
        return Decimal(0)


def register_user(user):
    uid = str(user.id)
    users = data.setdefault("users", {})
    u = users.get(uid)
    if u is None:
        users[uid] = {
            "name": user.full_name,
            "username": user.username or "",
            "joined": datetime.now().strftime("%d.%m.%Y %H:%M"),
        }
        save(data)
    else:
        changed = False
        if u.get("blocked"):
            u["blocked"] = False
            changed = True
        if (user.username or "") != u.get("username", ""):
            u["username"] = user.username or ""
            changed = True
        if changed:
            save(data)


def base_rate() -> Decimal:
    return Decimal(str(data["stars_per_gram"]))


def sell_promo_active() -> bool:
    p = data.get("sell_promo") or {}
    try:
        return bool(p.get("active")) and Decimal(str(p.get("rate"))) > 0
    except Exception:
        return False


def sell_rate() -> Decimal:
    """Курс скупки: акционный, если акция включена, иначе обычный."""
    if sell_promo_active():
        return Decimal(str(data["sell_promo"]["rate"]))
    return base_rate()


def sell_rate_block() -> str:
    if sell_promo_active():
        pr, br = sell_rate(), base_rate()
        pct = ""
        if br > 0 and pr > br:
            pct = f" (+{((pr - br) / br * 100).quantize(Decimal('0.1'))}%)"
        note = (data["sell_promo"].get("note") or "").strip()
        s = (
            "🔥 <b>АКЦИЯ НА СКУПКУ</b>\n"
            f"💎 Курс: 1 Gram = <b>{fmt_gram(pr)} ⭐</b> вместо <s>{fmt_gram(br)} ⭐</s>{pct}\n"
        )
        if note:
            s += f"📝 {esc(note)}\n"
        return s
    return f"📊 Курс: 1 Gram ≈ <b>{fmt_gram(base_rate())} ⭐</b>\n"


def pkg_promo(p):
    """(старая цена, выгода в ⭐, выгода в %) или None, если акции нет."""
    try:
        old = int(p.get("old_stars") or 0)
        stars = int(p["stars"])
    except Exception:
        return None
    if old > stars > 0:
        save_ = old - stars
        return old, save_, round(save_ * 100 / old)
    return None


def pkg_promo_line(p) -> str:
    pr = pkg_promo(p)
    if not pr:
        return ""
    old, save_, pct = pr
    s = f"🔥 <b>Акция:</b> <s>{old} ⭐</s> → <b>{p['stars']} ⭐</b>, выгода <b>{save_} ⭐ (−{pct}%)</b>\n"
    note = (p.get("promo_note") or "").strip()
    if note:
        s += f"📝 {esc(note)}\n"
    return s


def buy_promo_items() -> list:
    out = []
    for p in data["packages"].values():
        if pkg_promo(p):
            out.append(f"💎 <b>{esc(p['gram'])} Gram</b>\n{pkg_promo_line(p)}")
    return out


def buy_promo_block() -> str:
    items = buy_promo_items()
    return ("🔥 <b>Акционные предложения</b>\n" + "\n".join(items) + "\n") if items else ""


def promo_hint() -> str:
    if buy_promo_items() or sell_promo_active():
        return "🔥 <b>Действуют акции!</b> Подробности — в разделах «Купить» и «Продать».\n\n"
    return ""


def promo_announcement() -> str:
    parts = []
    bi = buy_promo_items()
    if bi:
        parts.append("🛒 <b>Покупка Gram</b>\n" + "\n".join(bi))
    if sell_promo_active():
        parts.append("💰 <b>Продажа Gram</b>\n" + sell_rate_block())
    if not parts:
        return ""
    return (
        f"🔥 <b>Акции NyxGram Exchange</b>\n{LINE}\n\n"
        + "\n".join(parts)
        + "\nУспейте воспользоваться — разделы «🛒 Купить Gram» и «💰 Продать Gram» в меню бота."
    )


def review_uname(r) -> str:
    """' @username' автора отзыва (берём из отзыва, а если там нет — из базы пользователей)."""
    u = (r.get("username") or "").strip()
    if not u:
        u = ((data.get("users", {}).get(str(r.get("user_id"))) or {}).get("username") or "").strip()
    return f" @{esc(u)}" if u else ""


def short(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def replace_msg(callback: CallbackQuery, text: str, reply_markup=None):
    """Удаляет сообщение с кнопками и отправляет новое."""
    try:
        await callback.message.delete()
    except Exception:
        # если удалить нельзя (например, сообщение старше 48ч) — редактируем
        try:
            await callback.message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            pass
        return
    await callback.message.answer(text, reply_markup=reply_markup)


class InReview(Filter):
    async def __call__(self, message: Message) -> bool:
        return bool(message.from_user) and str(message.from_user.id) in data.get("waiting_review", {})


class InWallet(Filter):
    async def __call__(self, message: Message) -> bool:
        return bool(message.from_user) and str(message.from_user.id) in data.get("waiting_wallet", {})


# ====================== ОБЯЗАТЕЛЬНАЯ ПОДПИСКА ======================

_sub_cache: dict = {}
_sub_error_reported = False


async def is_subscribed(uid: int):
    """True / False, либо None — если проверить не удалось (ошибка API)."""
    global _sub_error_reported
    if is_admin(uid):
        return True
    if _sub_cache.get(uid, 0) > time.time():
        return True
    try:
        m = await bot.get_chat_member(REQUIRED_CHANNEL, uid)
    except Exception as e:
        em = str(e).lower()
        if "user not found" in em or "participant" in em or "not a member" in em:
            _sub_cache.pop(uid, None)
            logger.info("Подписка: user=%s НЕ участник канала (%s)", uid, e)
            return False
        logger.error("Не удалось проверить подписку %s на %s: %s", uid, REQUIRED_CHANNEL, e)
        if not _sub_error_reported:
            _sub_error_reported = True
            for aid in ADMIN_IDS:
                try:
                    await bot.send_message(
                        aid,
                        f"⚠️ <b>Не удалось проверить подписку</b> на {esc(REQUIRED_CHANNEL)}.\n"
                        "Убедитесь, что бот добавлен в канал как администратор.\n"
                        f"<code>{esc(e)}</code>\n\n"
                        "Пока проблема не решена, бот пропускает всех без проверки."
                    )
                except Exception:
                    pass
        return None
    status = str(getattr(m.status, "value", m.status))
    ok = status in ("creator", "administrator", "member") or (
        status == "restricted" and bool(getattr(m, "is_member", False))
    )
    logger.info("Подписка: user=%s status=%s ok=%s", uid, status, ok)
    if ok:
        _sub_cache[uid] = time.time() + SUB_CACHE_TTL
    else:
        _sub_cache.pop(uid, None)
    return ok


def sub_prompt():
    text = (
        f"🔒 <b>Доступ ограничен</b>\n{LINE}\n"
        "Для использования бота необходимо подписаться на наш канал:\n\n"
        f"📢 Канал: {esc(REQUIRED_CHANNEL)}\n"
        + (f'🔗 <a href="{esc(CHANNEL_LINK)}">Перейти в канал</a>\n' if CHANNEL_LINK else "")
        + "\n"
        "После подписки нажмите «✅ Проверить подписку»."
    )
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="✅ Проверить подписку", callback_data="check_sub"))
    return text, b.as_markup()


class SubscriptionMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, ctx):
        user = ctx.get("event_from_user")
        if user is None or user.is_bot:
            return await handler(event, ctx)

        register_user(user)

        if not SUB_REQUIRED or is_admin(user.id):
            return await handler(event, ctx)
        # оплату обрабатываем всегда, чтобы не потерять платёж
        if isinstance(event, Message) and event.successful_payment:
            return await handler(event, ctx)
        if isinstance(event, CallbackQuery) and event.data == "check_sub":
            return await handler(event, ctx)

        status = await is_subscribed(user.id)
        if status is not False:   # True или None (ошибка проверки)
            return await handler(event, ctx)

        text, kb = sub_prompt()
        if isinstance(event, CallbackQuery):
            try:
                await event.answer("Сначала подпишитесь на канал", show_alert=True)
                if event.message:
                    await event.message.answer(text, reply_markup=kb)
            except Exception:
                pass
        else:
            await event.answer(text, reply_markup=kb)
        return None


router.message.outer_middleware(SubscriptionMiddleware())
router.callback_query.outer_middleware(SubscriptionMiddleware())


# ====================== КЛАВИАТУРЫ ======================

def main_kb(uid: int) -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="🛒 Купить Gram"), KeyboardButton(text="💰 Продать Gram"))
    b.row(KeyboardButton(text="📋 Мои заявки"), KeyboardButton(text="⭐ Отзывы"))
    b.row(KeyboardButton(text="💝 Пожертвовать"), KeyboardButton(text="🏆 Топ донатов"))
    b.row(KeyboardButton(text="🆘 Поддержка"))
    if is_admin(uid):
        b.row(KeyboardButton(text="🛠 Админ"))
    return b.as_markup(resize_keyboard=True)


def admin_kb() -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="📥 Заявки"), KeyboardButton(text="🏦 Банк"))
    b.row(KeyboardButton(text="💱 Сменить курс"), KeyboardButton(text="📦 Пакеты"))
    b.row(KeyboardButton(text="🔥 Акции"), KeyboardButton(text="📢 Рассылка"))
    b.row(KeyboardButton(text="🗑 Удалить отзывы"))
    b.row(KeyboardButton(text="« Назад"))
    return b.as_markup(resize_keyboard=True)


def packages_kb():
    b = InlineKeyboardBuilder()
    bg = bank_gram()
    for key, p in data["packages"].items():
        try:
            available = Decimal(str(p["gram"])) <= bg
        except Exception:
            available = False
        pr = pkg_promo(p)
        if not available:
            label = f"🔒 {p['gram']} Gram — нет в наличии"
        elif pr:
            label = f"🔥 {p['gram']} Gram — {p['stars']} ⭐ (−{pr[2]}%)"
        else:
            label = f"{p['gram']} Gram — {p['stars']} ⭐"
        b.row(InlineKeyboardButton(text=label, callback_data=f"pkg_{key}"))
    b.row(InlineKeyboardButton(text="« Отмена", callback_data="cancel"))
    return b.as_markup()


def packages_admin_kb():
    b = InlineKeyboardBuilder()
    for key, p in data["packages"].items():
        b.row(
            InlineKeyboardButton(text=f"❌ {key}: {p['gram']}g / {p['stars']}⭐", callback_data=f"delpack_{key}"),
            InlineKeyboardButton(text="🔥" if pkg_promo(p) else "🏷", callback_data=f"promopack_{key}")
        )
    b.row(InlineKeyboardButton(text="➕ Добавить пакет", callback_data="addpack"))
    b.row(InlineKeyboardButton(text="« Назад", callback_data="admin_back"))
    return b.as_markup()


def stars_kb():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="⭐ 1", callback_data="rate_1"))
    b.row(InlineKeyboardButton(text="⭐⭐ 2", callback_data="rate_2"))
    b.row(InlineKeyboardButton(text="⭐⭐⭐ 3", callback_data="rate_3"))
    b.row(InlineKeyboardButton(text="⭐⭐⭐⭐ 4", callback_data="rate_4"))
    b.row(InlineKeyboardButton(text="⭐⭐⭐⭐⭐ 5", callback_data="rate_5"))
    return b.as_markup()


def sell_confirm_kb():
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(text="✅ Перевел", callback_data="sell_done"),
        InlineKeyboardButton(text="❌ Отменить", callback_data="cancel")
    )
    return b.as_markup()


class BuyFSM(StatesGroup):
    wallet = State()


class SellFSM(StatesGroup):
    amount = State()
    confirm = State()


class AdminFSM(StatesGroup):
    rate = State()
    pack_key = State()
    pack_gram = State()
    pack_stars = State()
    bank_gram = State()
    bank_stars = State()
    broadcast = State()
    bank_add_gram = State()
    bank_add_stars = State()
    pack_old = State()
    pack_note = State()
    sellpromo_rate = State()
    sellpromo_note = State()


class ReviewEditFSM(StatesGroup):
    text = State()


class DonateFSM(StatesGroup):
    amount = State()


# ====================== ОСНОВНЫЕ ======================

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        f"💎 <b>NyxGram Exchange</b>\n{LINE}\n"
        "Надёжный обмен Gram на Telegram Stars.\n\n"
        f"📊 <b>Актуальный курс</b>\n1 Gram ≈ <b>{esc(data['stars_per_gram'])} ⭐</b>\n\n"
        f"{promo_hint()}"
        "Выберите нужный раздел в меню ниже.",
        reply_markup=main_kb(message.from_user.id)
    )
    w = data.get("waiting_wallet", {}).get(str(message.from_user.id))
    if w:
        await message.answer(
            f"💳 <b>Ожидается адрес кошелька</b>\n{LINE}\n"
            f"Оплата за <b>{esc(w['gram'])} Gram</b> получена.\n"
            "Для выдачи пришлите адрес TON-кошелька (UQ… / EQ…) одним сообщением."
        )


@router.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Твой ID:\n<code>{message.from_user.id}</code>")


@router.message(F.text == "🆘 Поддержка")
async def support(message: Message):
    await message.answer(
        f"🆘 <b>Служба поддержки</b>\n{LINE}\n"
        "Мы на связи и поможем с любым вопросом по обмену.\n\n"
        f"👤 Контакт: @{esc(SUPPORT_USERNAME)}"
    )


# ---------- Мои заявки (одним сообщением) ----------

@router.message(F.text == "📋 Мои заявки")
async def my_apps(message: Message):
    uid = message.from_user.id
    apps = [a for a in data.get("apps", []) if a.get("user_id") == uid][-10:]
    if not apps:
        await message.answer(f"📋 <b>Мои заявки</b>\n{LINE}\nУ вас пока нет заявок.")
        return

    status_map = {
        "pending": "⏳ Ожидает подтверждения",
        "accepted": "✅ Выполнена",
        "rejected": "❌ Отклонена"
    }

    blocks = []
    for a in reversed(apps):
        st = status_map.get(a.get("status"), esc(a.get("status")))
        typ = "🛒 Покупка" if a.get("type") == "buy" else "💰 Продажа"
        blocks.append(
            f"{typ} · <b>№{esc(a.get('id'))}</b>\n"
            f"├ Объём: <b>{esc(a.get('gram'))} Gram</b>\n"
            f"├ Сумма: <b>{esc(a.get('stars'))} ⭐</b>\n"
            f"├ Статус: {st}\n"
            f"└ Дата: {esc(a.get('date', '—'))}"
        )

    await message.answer(f"📋 <b>Мои заявки</b>\n{LINE}\n\n" + "\n\n".join(blocks))


# ---------- Отзывы (одним сообщением) ----------

def build_reviews_view(viewer_id: int, page: int = 0):
    """Возвращает (text, markup): одна страница отзывов (по 10 штук)."""
    all_reviews = list(reversed(data.get("reviews", [])))  # новые сверху
    if not all_reviews:
        return f"⭐ <b>Отзывы клиентов</b>\n{LINE}\nОтзывов пока нет. Станьте первым!", None

    per = USER_REVIEWS_PER_PAGE
    pages = max(1, (len(all_reviews) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = all_reviews[page * per:(page + 1) * per]

    header = f"⭐ <b>Отзывы клиентов</b> · стр. {page + 1}/{pages}\n{LINE}\n"

    def render(limit):
        blocks = []
        for idx, r in enumerate(chunk, 1):
            n = page * per + idx
            try:
                stars = "⭐" * max(1, min(5, int(r.get("stars", 5))))
            except Exception:
                stars = "⭐"
            line = f"<b>{n}.</b> {stars} <b>{esc(r.get('name', 'Аноним'))}</b>{review_uname(r)}"
            if r.get("date"):
                line += f" <i>({esc(r['date'])})</i>"
            line += f"\n{esc(short(r.get('text', ''), limit))}"
            blocks.append(line)
        return header + "\n" + "\n\n".join(blocks)

    # лимит Telegram — 4096 символов: при необходимости сокращаем тексты
    text = render(200)
    for lim in (140, 90, 50):
        if len(text) <= 3900:
            break
        text = render(lim)

    b = InlineKeyboardBuilder()
    for idx, r in enumerate(chunk, 1):
        n = page * per + idx
        rid = r.get("id")
        if rid and r.get("user_id") == viewer_id:
            b.row(
                InlineKeyboardButton(text=f"✏️ Изменить №{n}", callback_data=f"redit_{rid}"),
                InlineKeyboardButton(text=f"🗑 Удалить №{n}", callback_data=f"rdel_{rid}")
            )
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"rpage_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"rpage_{page + 1}"))
    if nav:
        b.row(*nav)
    markup = b.as_markup()
    return text, (markup if markup.inline_keyboard else None)


@router.message(F.text == "⭐ Отзывы")
async def show_reviews(message: Message):
    text, kb = build_reviews_view(message.from_user.id, 0)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("rpage_"))
async def reviews_page(callback: CallbackQuery):
    try:
        page = int(callback.data[6:])
    except ValueError:
        page = 0
    text, kb = build_reviews_view(callback.from_user.id, page)
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await callback.answer()


@router.message(F.text == "« Назад")
async def back_main(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню:", reply_markup=main_kb(message.from_user.id))


# ====================== ПОКУПКА ======================

@router.message(F.text == "🛒 Купить Gram")
async def buy_start(message: Message, state: FSMContext):
    await state.clear()
    if not data["packages"]:
        await message.answer("Пакетов пока нет.")
        return
    bg = bank_gram()
    if bg <= 0:
        await message.answer(
            f"🛒 <b>Покупка Gram</b>\n{LINE}\n"
            "⏳ В данный момент Gram временно нет в наличии.\n"
            "Пожалуйста, обратитесь позже."
        )
        return
    await message.answer(
        f"🛒 <b>Покупка Gram</b>\n{LINE}\n"
        f"📦 В наличии: <b>{fmt_gram(bg)} Gram</b>\n\n"
        f"{buy_promo_block()}"
        "Выберите подходящий пакет.\n"
        "Оплата производится в Telegram Stars ⭐",
        reply_markup=packages_kb()
    )


def drop_user_pending(uid: int):
    pb = data.get("pending_buys", {})
    for k in [k for k, v in pb.items() if v.get("user_id") == uid or k == str(uid)]:
        pb.pop(k, None)


@router.callback_query(F.data.startswith("pkg_"))
async def buy_choose_pkg(callback: CallbackQuery, state: FSMContext):
    key = callback.data[4:]
    pkg = data["packages"].get(key)
    if not pkg:
        await callback.answer("Пакет не найден", show_alert=True)
        return

    gram = str(pkg["gram"])
    stars = int(pkg["stars"])
    uid = callback.from_user.id

    if Decimal(gram) > bank_gram():
        left = fmt_gram(bank_gram())
        await callback.answer(
            f"В наличии только {left} Gram. Выберите пакет поменьше." if bank_gram() > 0
            else "Gram временно нет в наличии.",
            show_alert=True
        )
        return

    # у каждого счёта свой payload — несколько счетов не перезаписывают друг друга
    payload = "p_" + uuid.uuid4().hex[:16]
    data.setdefault("pending_buys", {})[payload] = {
        "user_id": uid,
        "gram": gram,
        "stars": stars,
        "pkg_key": key,
        "time": int(time.time())
    }
    save(data)

    await state.clear()

    prices = [LabeledPrice(label=f"{gram} Gram", amount=stars)]
    try:
        await bot.send_invoice(
            chat_id=uid,
            title=f"Покупка {gram} Gram",
            description=f"{gram} Gram",
            payload=payload,
            currency="XTR",
            prices=prices,
            provider_token="",
        )
        await callback.message.answer(
            f"🧾 <b>Счёт на оплату</b>\n{LINE}\n"
            f"Пакет: <b>{esc(gram)} Gram</b>\n"
            f"Стоимость: <b>{stars} ⭐</b>\n"
            f"{pkg_promo_line(pkg)}\n"
            "Оплатите счёт выше ⬆️\n"
            "После оплаты бот запросит адрес вашего TON-кошелька."
        )
    except Exception as e:
        logger.exception("send_invoice failed")
        await callback.message.answer(f"⚠️ Не удалось создать счёт. Попробуйте позже.\n<code>{esc(e)}</code>")
        data["pending_buys"].pop(payload, None)
        save(data)

    await callback.answer()


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    p = q.invoice_payload or ""
    # "buy_..." — старый формат payload (счета, выставленные до обновления)
    if p.startswith("p_"):
        pend = data.get("pending_buys", {}).get(p)
        if not pend:
            await q.answer(ok=False, error_message="Счёт устарел. Выберите пакет заново.")
            return
        try:
            enough = Decimal(str(pend["gram"])) <= bank_gram()
        except Exception:
            enough = False
        if not enough:
            await q.answer(ok=False, error_message="Gram в наличии закончились. Попробуйте позже.")
            return
    if p.startswith("d_") and p not in data.get("pending_donates", {}):
        await q.answer(ok=False, error_message="Счёт устарел. Создайте пожертвование заново.")
        return
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_payment(message: Message, state: FSMContext):
    """Срабатывает ТОЛЬКО после реальной оплаты звёзд"""
    pay = message.successful_payment
    uid = str(message.from_user.id)

    # пожертвование — отдельная ветка
    if (pay.invoice_payload or "").startswith("d_"):
        await handle_donation_payment(message, pay)
        return

    pb = data.setdefault("pending_buys", {})
    pending = pb.pop(pay.invoice_payload, None) or pb.pop(uid, None) or {}
    d = await state.get_data()

    total_gram = pending.get("gram") or d.get("total_gram") or "?"
    total_stars = pay.total_amount

    # списываем проданные Gram из банка
    try:
        left = bank_gram() - Decimal(str(total_gram))
        if left < 0:
            logger.warning("Банк Gram ушёл в минус: %s", left)
            left = Decimal(0)
        data["bank_gram"] = str(left)
    except Exception:
        logger.exception("Не удалось списать Gram из банка")

    # Запоминаем в файле: если бот перезапустится, оплата не потеряется
    data.setdefault("waiting_wallet", {})[uid] = {"gram": total_gram, "stars": total_stars}
    save(data)

    await state.set_state(BuyFSM.wallet)

    await message.answer(
        f"✅ <b>Оплата получена</b>\n{LINE}\n"
        f"Оплачено: <b>{total_stars} ⭐</b>\n"
        f"К получению: <b>{esc(total_gram)} Gram</b>\n\n"
        "Укажите адрес вашего TON-кошелька (UQ… / EQ…) для выдачи:"
    )


TON_RE = re.compile(r"^(UQ|EQ)[A-Za-z0-9_\-]{46}$")


@router.message(or_f(StateFilter(BuyFSM.wallet), InWallet()), F.text)
async def buy_wallet(message: Message, state: FSMContext):
    user = message.from_user
    uid = str(user.id)
    wallet = (message.text or "").strip()
    if not TON_RE.match(wallet):
        await message.answer("⚠️ Некорректный адрес. TON-кошелёк начинается с UQ или EQ и содержит 48 символов.\nПришлите адрес ещё раз:")
        return

    w = data.get("waiting_wallet", {}).get(uid)
    d = await state.get_data()
    gram = (w or {}).get("gram") or d.get("total_gram", "?")
    stars = (w or {}).get("stars") or d.get("total_stars", 0)

    await state.clear()
    data.get("waiting_wallet", {}).pop(uid, None)

    app_id = str(uuid.uuid4())[:8]
    app = {
        "id": app_id,
        "type": "buy",
        "user_id": user.id,
        "username": user.username or "",
        "name": user.full_name,
        "gram": gram,
        "stars": stars,
        "wallet": wallet,
        "reserved": True,
        "status": "pending",
        "created": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M")
    }
    data["apps"].append(app)
    save(data)

    uname = f"@{esc(user.username)}" if user.username else "нет"
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Принять", callback_data=f"acc_{app_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej_{app_id}")
    )

    text = (
        f"🛒 <b>Заявка на покупку</b> · №{app_id}\n{LINE}\n"
        f"👤 Клиент: {esc(user.full_name)} ({uname})\n"
        f"🆔 ID: <code>{user.id}</code>\n"
        f"💎 Объём: <b>{esc(gram)} Gram</b>\n"
        f"⭐ Оплачено: <b>{esc(stars)}</b>\n"
        f"👛 Кошелёк: <code>{esc(wallet)}</code>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s: %s", aid, e)

    await message.answer(
        f"✅ <b>Заявка оформлена</b>\n{LINE}\n"
        f"Номер: <b>№{app_id}</b>\n"
        "Gram будут выданы после проверки. Статус можно отслеживать в разделе «📋 Мои заявки».",
        reply_markup=main_kb(user.id)
    )


# ====================== ПРОДАЖА ======================

@router.message(F.text == "💰 Продать Gram")
async def sell_start(message: Message, state: FSMContext):
    await state.clear()
    max_g = max_sell_gram()
    if max_g < Decimal(str(data["min_sell"])):
        await message.answer(
            f"💰 <b>Продажа Gram</b>\n{LINE}\n"
            "⏳ В данный момент приём Gram временно приостановлен.\n"
            "Пожалуйста, обратитесь позже."
        )
        return
    await state.set_state(SellFSM.amount)
    await message.answer(
        f"💰 <b>Продажа Gram</b>\n{LINE}\n"
        f"{sell_rate_block()}"
        f"📉 Минимальный объём: <b>{esc(data['min_sell'])} Gram</b>\n"
        f"📈 Максимальный объём сейчас: <b>{fmt_gram(max_g)} Gram</b>\n\n"
        "Укажите количество Gram, которое хотите продать:"
    )


@router.message(SellFSM.amount, F.text)
async def sell_amount(message: Message, state: FSMContext):
    try:
        amount = Decimal(message.text.replace(",", ".").strip())
        if not amount.is_finite():
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите числовое значение, например: 10 или 2.5")
        return

    if amount < Decimal(data["min_sell"]):
        await message.answer(f"⚠️ Минимальный объём продажи — {data['min_sell']} Gram")
        return
    if amount > MAX_SELL_GRAM:
        await message.answer("⚠️ Указана слишком большая сумма. Введите корректное значение:")
        return

    stars = int(amount * sell_rate())
    if stars > bank_stars():
        await message.answer(
            f"⚠️ <b>Превышен лимит приёма</b>\n{LINE}\n"
            f"Сейчас мы можем принять не более <b>{fmt_gram(max_sell_gram())} Gram</b>.\n"
            "Укажите меньшее значение:"
        )
        return
    await state.update_data(amount=str(amount), stars=stars)
    await state.set_state(SellFSM.confirm)

    try:
        await message.delete()
    except Exception:
        pass

    text = (
        f"📑 <b>Оформление продажи</b>\n{LINE}\n"
        f"Объём: <b>{amount} Gram</b>\n"
        f"К получению: <b>≈ {stars} ⭐</b>\n\n"
        f"<b>Порядок действий:</b>\n"
        f"1️⃣ Переведите <b>{amount} Gram</b> на аккаунт @{esc(ADMIN_USERNAME)}\n"
        f"2️⃣ Нажмите «✅ Перевел» для подтверждения\n\n"
        "После проверки перевода заявка будет исполнена."
    )
    await message.answer(text, reply_markup=sell_confirm_kb())


@router.callback_query(F.data == "sell_done")
async def sell_done(callback: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("amount"):
        await callback.answer("Сессия устарела, начните заново", show_alert=True)
        await state.clear()
        return

    user = callback.from_user
    await state.clear()

    # повторная проверка банка + резервирование звёзд под эту заявку
    stars_needed = int(d["stars"])
    if stars_needed > bank_stars():
        await replace_msg(
            callback,
            f"⚠️ <b>Приём временно недоступен</b>\n{LINE}\n"
            "Лимит выплат на данный момент исчерпан. Пожалуйста, обратитесь позже.",
            reply_markup=main_kb(user.id)
        )
        await callback.answer()
        return
    data["bank_stars"] = bank_stars() - stars_needed

    app_id = str(uuid.uuid4())[:8]
    app = {
        "id": app_id,
        "type": "sell",
        "user_id": user.id,
        "username": user.username or "",
        "name": user.full_name,
        "gram": d["amount"],
        "stars": d["stars"],
        "wallet": "Перевел (кнопка)",
        "reserved_stars": d["stars"],
        "status": "pending",
        "created": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M")
    }
    data["apps"].append(app)
    save(data)

    uname = f"@{esc(user.username)}" if user.username else "нет"
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Принять", callback_data=f"acc_{app_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej_{app_id}")
    )

    text = (
        f"💰 <b>Заявка на продажу</b> · №{app_id}\n{LINE}\n"
        f"👤 Клиент: {esc(user.full_name)} ({uname})\n"
        f"🆔 ID: <code>{user.id}</code>\n"
        f"💎 Объём: <b>{esc(d['amount'])} Gram</b>\n"
        f"⭐ К выплате: <b>≈ {esc(d['stars'])}</b>\n"
        f"📌 Клиент подтвердил перевод"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s: %s", aid, e)

    await replace_msg(
        callback,
        f"✅ <b>Заявка отправлена</b>\n{LINE}\n"
        f"Номер: <b>№{app_id}</b>\n"
        "Мы проверим перевод и уведомим вас о результате.",
        reply_markup=main_kb(user.id)
    )
    await callback.answer()


# ====================== ОТМЕНА ======================

@router.callback_query(F.data == "cancel")
async def cancel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    drop_user_pending(callback.from_user.id)
    save(data)
    await replace_msg(callback, "❌ Операция отменена.")
    await callback.answer("Отменено")


# ====================== ПРИНЯТЬ / ОТКЛОНИТЬ ======================

@router.callback_query(F.data.startswith("acc_"))
async def accept_app(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    app_id = callback.data[4:]
    app = next((a for a in data["apps"] if a["id"] == app_id), None)
    if not app or app["status"] != "pending":
        await callback.answer("Уже обработана", show_alert=True)
        return

    app["status"] = "accepted"
    data.setdefault("waiting_review", {})[str(app["user_id"])] = app_id
    save(data)

    try:
        await bot.send_message(
            app["user_id"],
            f"✅ <b>Заявка №{app_id} выполнена</b>\n{LINE}\n"
            "Благодарим за сотрудничество!\n\n"
            "Будем признательны за отзыв — напишите его одним сообщением:"
        )
    except Exception as e:
        logger.warning("Не удалось уведомить пользователя %s: %s", app["user_id"], e)

    try:
        await callback.message.edit_text(callback.message.html_text + "\n\n✅ <b>ПРИНЯТО</b>")
    except Exception:
        pass
    await callback.answer("Принято")


@router.callback_query(F.data.startswith("rej_"))
async def reject_app(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    app_id = callback.data[4:]
    app = next((a for a in data["apps"] if a["id"] == app_id), None)
    if not app or app["status"] != "pending":
        await callback.answer("Уже обработана", show_alert=True)
        return

    app["status"] = "rejected"
    # возвращаем зарезервированное обратно в банк
    try:
        if app.get("type") == "buy" and app.get("reserved"):
            data["bank_gram"] = str(bank_gram() + Decimal(str(app["gram"])))
        elif app.get("type") == "sell" and app.get("reserved_stars"):
            data["bank_stars"] = bank_stars() + int(app["reserved_stars"])
    except Exception:
        logger.exception("Не удалось вернуть резерв в банк")
    save(data)

    try:
        await bot.send_message(
            app["user_id"],
            f"❌ <b>Заявка №{app_id} отклонена</b>\n{LINE}\n"
            f"По вопросам обратитесь в поддержку: @{esc(SUPPORT_USERNAME)}"
        )
    except Exception as e:
        logger.warning("Не удалось уведомить пользователя %s: %s", app["user_id"], e)

    try:
        await callback.message.edit_text(callback.message.html_text + "\n\n❌ <b>ОТКЛОНЕНО</b>")
    except Exception:
        pass
    await callback.answer("Отклонено")


# ====================== ОТЗЫВЫ ======================

# StateFilter(None): не перехватываем текст, если человек сейчас в другом диалоге
# (ввод суммы, кошелька, редактирование отзыва и т.д.)
@router.message(InReview(), StateFilter(None), F.text)
async def review_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("✍️ Пожалуйста, опишите ваш опыт чуть подробнее:")
        return
    if len(text) > 1000:
        await message.answer("Слишком длинный отзыв (максимум 1000 символов). Сократите:")
        return

    uid = str(message.from_user.id)
    await state.update_data(review_text=text, edit_review_id=None)
    if uid in data.get("waiting_review", {}):
        del data["waiting_review"][uid]
        save(data)

    await message.answer(f"⭐ <b>Оцените качество обслуживания</b>\n{LINE}\nВыберите оценку от 1 до 5:", reply_markup=stars_kb())


@router.callback_query(F.data.regexp(r"^rate_[1-5]$"))
async def rate_review(callback: CallbackQuery, state: FSMContext):
    stars = int(callback.data[5:])
    d = await state.get_data()
    text = d.get("review_text")

    if not text:
        # бот перезапускался или кнопку нажали повторно
        await callback.answer("Сессия устарела. Напишите отзыв заново.", show_alert=True)
        try:
            await callback.message.delete()
        except Exception:
            pass
        return

    await state.clear()
    edit_id = d.get("edit_review_id")

    if edit_id:
        found = False
        for r in data.get("reviews", []):
            if r.get("id") == edit_id and r.get("user_id") == callback.from_user.id:
                r["text"] = text
                r["stars"] = stars
                r["date"] = datetime.now().strftime("%d.%m.%Y %H:%M")
                found = True
                break
        save(data)
        await replace_msg(callback, f"✅ <b>Отзыв обновлён</b>\n{LINE}\nСпасибо за ваше мнение!" if found else "Отзыв не найден.")
        await callback.answer()
        return

    review = {
        "id": str(uuid.uuid4())[:8],
        "user_id": callback.from_user.id,
        "name": callback.from_user.full_name,
        "username": callback.from_user.username or "",
        "text": text,
        "stars": stars,
        "time": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M")
    }
    data.setdefault("reviews", []).append(review)
    data["reviews"] = data["reviews"][-500:]
    save(data)

    await replace_msg(callback, f"✅ <b>Отзыв сохранён</b>\n{LINE}\nСпасибо за ваше мнение!")
    await callback.answer()


@router.callback_query(F.data.startswith("rdel_"))
async def review_delete(callback: CallbackQuery):
    rid = callback.data[5:]
    reviews = data.get("reviews", [])
    new_list = [r for r in reviews if not (r.get("id") == rid and r.get("user_id") == callback.from_user.id)]
    if len(new_list) == len(reviews):
        await callback.answer("Отзыв не найден или он не ваш", show_alert=True)
        return
    data["reviews"] = new_list
    save(data)
    await replace_msg(callback, "🗑 <b>Отзыв удалён</b>")
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("redit_"))
async def review_edit_start(callback: CallbackQuery, state: FSMContext):
    rid = callback.data[6:]
    review = next((r for r in data.get("reviews", []) if r.get("id") == rid and r.get("user_id") == callback.from_user.id), None)
    if not review:
        await callback.answer("Отзыв не найден", show_alert=True)
        return
    await state.set_state(ReviewEditFSM.text)
    await state.update_data(edit_review_id=rid, review_text=None)
    await callback.message.answer(
        f"✏️ <b>Редактирование отзыва</b>\n{LINE}\n"
        f"Текущий текст:\n<i>{esc(review.get('text', ''))}</i>\n\n"
        "Напишите новый текст отзыва:"
    )
    await callback.answer()


@router.message(ReviewEditFSM.text, F.text)
async def review_edit_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("Слишком короткий текст. Напишите ещё раз:")
        return
    if len(text) > 1000:
        await message.answer("Слишком длинный отзыв (максимум 1000 символов). Сократите:")
        return
    await state.update_data(review_text=text)
    await message.answer(f"⭐ <b>Новая оценка</b>\n{LINE}\nВыберите оценку от 1 до 5:", reply_markup=stars_kb())


# ====================== АДМИН ======================

@router.message(F.text == "🛠 Админ")
async def admin_menu(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    pending = sum(1 for a in data["apps"] if a["status"] == "pending")
    await message.answer(
        f"🛠 <b>Панель администратора</b>\n{LINE}\n"
        f"📊 Курс: <b>{esc(data['stars_per_gram'])} ⭐</b> за 1 Gram\n"
        f"📥 Заявок в ожидании: <b>{pending}</b>\n"
        f"📦 Пакетов: <b>{len(data['packages'])}</b>\n"
        f"⭐ Отзывов: <b>{len(data.get('reviews', []))}</b>\n"
        f"👥 Пользователей: <b>{len(data.get('users', {}))}</b>\n"
        f"🏦 Банк: <b>{fmt_gram(bank_gram())} Gram</b> / <b>{bank_stars()} ⭐</b>",
        reply_markup=admin_kb()
    )


@router.message(F.text == "📥 Заявки")
async def admin_pending(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    pending = [a for a in data["apps"] if a["status"] == "pending"]
    if not pending:
        await message.answer("Нет ожидающих заявок.")
        return
    for a in pending[-12:]:
        uname = f"@{esc(a['username'])}" if a.get("username") else "нет"
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="✅", callback_data=f"acc_{a['id']}"),
            InlineKeyboardButton(text="❌", callback_data=f"rej_{a['id']}")
        )
        await message.answer(
            f"#{a['id']} | {esc(a['type'])}\n"
            f"{esc(a['name'])} ({uname})\n"
            f"{esc(a['gram'])} Gram | {esc(a['stars'])} ⭐\n"
            f"<code>{esc(a.get('wallet', ''))}</code>",
            reply_markup=kb.as_markup()
        )


@router.message(F.text == "💱 Сменить курс")
async def admin_rate_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminFSM.rate)
    await message.answer(
        f"Текущий курс: <b>{esc(data['stars_per_gram'])}</b>\n\n"
        "Введите новый курс (например 16.2):"
    )


@router.message(AdminFSM.rate, F.text)
async def admin_rate_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        rate = Decimal(message.text.replace(",", ".").strip())
        if not rate.is_finite() or rate <= 0:
            raise ValueError
    except Exception:
        await message.answer("Неверное число. Попробуйте ещё раз:")
        return
    data["stars_per_gram"] = str(rate)
    save(data)
    await state.clear()
    await message.answer(f"✅ Курс: 1 Gram = <b>{rate}</b> ⭐", reply_markup=admin_kb())


# ---------- Админ: удаление любых отзывов ----------

def build_admin_reviews_view(page: int):
    reviews = list(reversed(data.get("reviews", [])))  # новые сверху
    if not reviews:
        return "Отзывов нет.", None

    per = ADMIN_REVIEWS_PER_PAGE
    pages = max(1, (len(reviews) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = reviews[page * per:(page + 1) * per]

    lines = [f"<b>🗑 Отзывы (стр. {page + 1}/{pages}, всего {len(reviews)})</b>\n"
             "Нажмите на номер, чтобы удалить отзыв:"]
    del_buttons = []
    for idx, r in enumerate(chunk):
        n = page * per + idx + 1
        try:
            stars = "⭐" * max(1, min(5, int(r.get("stars", 5))))
        except Exception:
            stars = "⭐"
        uname = review_uname(r)
        lines.append(
            f"\n<b>{n}.</b> {stars} <b>{esc(r.get('name', 'Аноним'))}</b>{uname} "
            f"<i>({esc(r.get('date', ''))})</i>\n"
            f"{esc(short(r.get('text', ''), 250))}"
        )
        del_buttons.append(
            InlineKeyboardButton(text=f"🗑 №{n}", callback_data=f"adel_{r.get('id')}_{page}")
        )

    b = InlineKeyboardBuilder()
    for i in range(0, len(del_buttons), 3):
        b.row(*del_buttons[i:i + 3])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"apage_{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"apage_{page + 1}"))
    if nav:
        b.row(*nav)
    b.row(InlineKeyboardButton(text="« Закрыть", callback_data="admin_back"))
    return "\n".join(lines), b.as_markup()


@router.message(F.text == "🗑 Удалить отзывы")
async def admin_reviews(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    text, kb = build_admin_reviews_view(0)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("apage_"))
async def admin_reviews_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        page = int(callback.data[6:])
    except ValueError:
        page = 0
    text, kb = build_admin_reviews_view(page)
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("adel_"))
async def admin_review_delete(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    try:
        _, rid, page = callback.data.split("_")
        page = int(page)
    except ValueError:
        await callback.answer("Ошибка данных", show_alert=True)
        return

    reviews = data.get("reviews", [])
    new_list = [r for r in reviews if r.get("id") != rid]
    if len(new_list) == len(reviews):
        await callback.answer("Отзыв уже удалён", show_alert=True)
    else:
        data["reviews"] = new_list
        save(data)
        await callback.answer("🗑 Отзыв удалён")

    # обновляем список (если на странице ничего не осталось — view сам вернёт последнюю страницу)
    text, kb = build_admin_reviews_view(page)
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass


# ---------- Админ: пакеты ----------

@router.message(F.text == "📦 Пакеты")
async def admin_packages(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "<b>📦 Управление пакетами</b>\n"
        "❌ — удалить пакет, 🔥 / 🏷 — настроить акцию, либо добавьте новый:",
        reply_markup=packages_admin_kb()
    )


@router.callback_query(F.data.startswith("delpack_"))
async def del_package(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    key = callback.data[8:]
    if key in data["packages"]:
        del data["packages"][key]
        save(data)
        await callback.answer("Удалено")
    else:
        await callback.answer("Уже удалён")
    try:
        await callback.message.edit_text(
            "<b>📦 Управление пакетами</b>",
            reply_markup=packages_admin_kb()
        )
    except Exception:
        pass


@router.callback_query(F.data == "addpack")
async def add_pack_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminFSM.pack_key)
    await state.update_data(edit_key=None)
    await callback.message.answer(
        "Введите ключ пакета (латиницей, например <code>buy_25</code>):"
    )
    await callback.answer()


@router.message(AdminFSM.pack_key, F.text)
async def add_pack_key(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    key = re.sub(r"[^a-z0-9_]", "", message.text.strip().lower().replace(" ", "_"))
    if not key:
        await message.answer("Ключ должен содержать латинские буквы/цифры. Попробуйте ещё раз:")
        return
    if not key.startswith("buy_"):
        key = "buy_" + key
    await state.update_data(new_key=key)
    await state.set_state(AdminFSM.pack_gram)
    await message.answer("Сколько Gram в пакете? (например 25):")


@router.message(AdminFSM.pack_gram, F.text)
async def add_pack_gram(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        gram = Decimal(message.text.replace(",", ".").strip())
        if not gram.is_finite() or gram <= 0:
            raise ValueError
    except Exception:
        await message.answer("Введите положительное число:")
        return
    await state.update_data(new_gram=str(gram))
    await state.set_state(AdminFSM.pack_stars)
    await message.answer("Сколько звёзд стоит пакет? (целое число):")


@router.message(AdminFSM.pack_stars, F.text)
async def add_pack_stars(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        stars = int(message.text.strip())
        if stars <= 0:
            raise ValueError
    except Exception:
        await message.answer("Введите целое положительное число:")
        return

    await state.update_data(new_stars=stars)
    await state.set_state(AdminFSM.pack_old)
    await message.answer(
        f"🔥 <b>Акция</b>\n{LINE}\n"
        f"Цена пакета: <b>{stars} ⭐</b>\n\n"
        "Если пакет акционный, введите <b>прежнюю цену</b> в ⭐ (она будет зачёркнута, "
        "а выгода посчитается автоматически).\n"
        "Если акции нет — отправьте 0:"
    )


async def finish_package(message: Message, state: FSMContext, old: int, note: str):
    d = await state.get_data()
    edit_key = d.get("edit_key")
    if edit_key:
        pkg = data["packages"].get(edit_key)
        if not pkg:
            await state.clear()
            await message.answer("Пакет не найден.", reply_markup=admin_kb())
            return
        key = edit_key
    else:
        key = d["new_key"]
        pkg = {"gram": d["new_gram"], "stars": int(d["new_stars"])}
        data["packages"][key] = pkg

    if old:
        pkg["old_stars"] = old
        pkg["promo_note"] = note
    else:
        pkg.pop("old_stars", None)
        pkg.pop("promo_note", None)
    save(data)
    await state.clear()

    text = f"✅ <b>Пакет сохранён</b>\n{LINE}\n<code>{esc(key)}</code> → {esc(pkg['gram'])} Gram за {pkg['stars']} ⭐\n"
    text += pkg_promo_line(pkg)
    if old:
        text += "\nРазослать клиентам об акции можно в разделе «🔥 Акции»."
    await message.answer(text, reply_markup=admin_kb())


@router.message(AdminFSM.pack_old, F.text)
async def pack_old_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        old = int(message.text.strip())
        if old < 0:
            raise ValueError
    except Exception:
        await message.answer("Введите целое число (0 — без акции):")
        return

    d = await state.get_data()
    if d.get("edit_key"):
        pkg = data["packages"].get(d["edit_key"])
        if not pkg:
            await state.clear()
            await message.answer("Пакет не найден.", reply_markup=admin_kb())
            return
        cur = int(pkg["stars"])
    else:
        cur = int(d["new_stars"])

    if old == 0:
        await finish_package(message, state, 0, "")
        return
    if old <= cur:
        await message.answer(f"⚠️ Прежняя цена должна быть выше текущей ({cur} ⭐). Введите ещё раз (0 — без акции):")
        return

    await state.update_data(new_old=old)
    await state.set_state(AdminFSM.pack_note)
    await message.answer(
        "Введите короткое описание акции (например «Только до воскресенья»)\n"
        "или отправьте «-», чтобы пропустить:"
    )


@router.message(AdminFSM.pack_note, F.text)
async def pack_note_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    note = message.text.strip()
    if note == "-":
        note = ""
    d = await state.get_data()
    await finish_package(message, state, int(d.get("new_old", 0)), short(note, 150))


@router.callback_query(F.data.startswith("promopack_"))
async def promo_pack_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    key = callback.data[len("promopack_"):]
    pkg = data["packages"].get(key)
    if not pkg:
        await callback.answer("Пакет не найден", show_alert=True)
        return
    await state.set_state(AdminFSM.pack_old)
    await state.update_data(edit_key=key)
    await callback.message.answer(
        f"🔥 <b>Акция для пакета {esc(pkg['gram'])} Gram</b>\n{LINE}\n"
        f"Текущая цена: <b>{pkg['stars']} ⭐</b>\n\n"
        "Введите <b>прежнюю цену</b> в ⭐ (она будет зачёркнута).\n"
        "Отправьте 0, чтобы снять акцию:"
    )
    await callback.answer()


@router.callback_query(F.data == "admin_back")
async def admin_back_cb(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()


# ---------- Админ: банк ----------

def bank_view():
    text = (
        f"🏦 <b>Банк</b>\n{LINE}\n"
        f"💎 Gram для покупки клиентами: <b>{fmt_gram(bank_gram())}</b>\n"
        f"⭐ Звёзды для выплат за продажу: <b>{bank_stars()}</b>\n"
        f"📈 Можно принять сейчас: <b>{fmt_gram(max_sell_gram())} Gram</b>\n\n"
        "Покупка списывает Gram из банка, продажа резервирует звёзды "
        "(при отклонении заявки резерв возвращается).\n"
        "➕ Пополнение — клиентам автоматически уйдёт уведомление.\n✏️ Задать — ручная правка без уведомления."
    )
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(text="➕ Пополнить Gram", callback_data="bankadd_gram"),
        InlineKeyboardButton(text="➕ Пополнить звёзды", callback_data="bankadd_stars")
    )
    b.row(
        InlineKeyboardButton(text="✏️ Задать Gram", callback_data="bank_gram"),
        InlineKeyboardButton(text="✏️ Задать звёзды", callback_data="bank_stars")
    )
    return text, b.as_markup()


@router.message(F.text == "🏦 Банк")
async def admin_bank(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    text, kb = bank_view()
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.in_({"bank_gram", "bank_stars"}))
async def admin_bank_edit(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if callback.data == "bank_gram":
        await state.set_state(AdminFSM.bank_gram)
        await callback.message.answer(
            f"Сейчас в банке: <b>{fmt_gram(bank_gram())} Gram</b>\n"
            "Введите новое количество Gram (0 — закрыть покупку):"
        )
    else:
        await state.set_state(AdminFSM.bank_stars)
        await callback.message.answer(
            f"Сейчас в банке: <b>{bank_stars()} ⭐</b>\n"
            "Введите новое количество звёзд (0 — закрыть приём продаж):"
        )
    await callback.answer()


@router.message(AdminFSM.bank_gram, F.text)
async def admin_bank_gram_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        v = Decimal(message.text.replace(",", ".").strip())
        if not v.is_finite() or v < 0 or v > Decimal("1000000000"):
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите число от 0 и выше, например: 250 или 12.5")
        return
    data["bank_gram"] = str(v)
    save(data)
    await state.clear()
    text, kb = bank_view()
    await message.answer("✅ Банк Gram обновлён.\n\n" + text, reply_markup=kb)


@router.message(AdminFSM.bank_stars, F.text)
async def admin_bank_stars_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        v = int(message.text.strip())
        if v < 0 or v > 1_000_000_000:
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите целое число от 0 и выше, например: 5000")
        return
    data["bank_stars"] = v
    save(data)
    await state.clear()
    text, kb = bank_view()
    await message.answer("✅ Банк звёзд обновлён.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data.in_({"bankadd_gram", "bankadd_stars"}))
async def admin_bank_add_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if callback.data == "bankadd_gram":
        await state.set_state(AdminFSM.bank_add_gram)
        await callback.message.answer(
            f"Сейчас в банке: <b>{fmt_gram(bank_gram())} Gram</b>\n"
            "На сколько Gram пополнить? (например 5):"
        )
    else:
        await state.set_state(AdminFSM.bank_add_stars)
        await callback.message.answer(
            f"Сейчас в банке: <b>{bank_stars()} ⭐</b>\n"
            "На сколько звёзд пополнить? (например 500):"
        )
    await callback.answer()


@router.message(AdminFSM.bank_add_gram, F.text)
async def admin_bank_add_gram(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        v = Decimal(message.text.replace(",", ".").strip())
        if not v.is_finite() or v <= 0 or v > Decimal("1000000000"):
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите положительное число, например: 5 или 2.5")
        return
    new = bank_gram() + v
    data["bank_gram"] = str(new)
    save(data)
    await state.clear()
    text, kb = bank_view()
    await message.answer("✅ Банк Gram пополнен, уведомление клиентам отправляется.\n\n" + text, reply_markup=kb)
    start_broadcast(
        message.from_user.id,
        f"🏦 <b>Банк пополнен</b>\n{LINE}\n"
        f"💎 Gram: <b>+{fmt_gram(v)}</b>\n"
        f"📦 Общий банк: <b>{fmt_gram(new)} Gram</b>\n\n"
        "Пакеты доступны в разделе «🛒 Купить Gram»."
    )


@router.message(AdminFSM.bank_add_stars, F.text)
async def admin_bank_add_stars(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        v = int(message.text.strip())
        if v <= 0 or v > 1_000_000_000:
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите целое положительное число, например: 500")
        return
    new = bank_stars() + v
    data["bank_stars"] = new
    save(data)
    await state.clear()
    text, kb = bank_view()
    await message.answer("✅ Банк звёзд пополнен, уведомление клиентам отправляется.\n\n" + text, reply_markup=kb)
    start_broadcast(
        message.from_user.id,
        f"🏦 <b>Банк пополнен</b>\n{LINE}\n"
        f"⭐ Звёзды: <b>+{v}</b>\n"
        f"📦 Общий банк звёзд: <b>{new} ⭐</b>\n"
        f"📈 Принимаем до <b>{fmt_gram(max_sell_gram())} Gram</b>\n\n"
        "Продажа доступна в разделе «💰 Продать Gram»."
    )


# ---------- Админ: акции ----------

def promo_menu_view():
    items = buy_promo_items()
    text = f"🔥 <b>Акции</b>\n{LINE}\n\n🛒 <b>Акционные пакеты</b>\n"
    text += ("\n".join(items) if items else "Нет акционных пакетов.\n")
    text += "\n💰 <b>Акция на скупку</b>\n"
    if sell_promo_active():
        text += sell_rate_block()
    else:
        text += f"Выключена. Обычный курс: {fmt_gram(base_rate())} ⭐ за 1 Gram.\n"
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="📦 Акционные пакеты", callback_data="promo_packs"))
    b.row(InlineKeyboardButton(text="💰 Настроить скупку по акции", callback_data="sellpromo_set"))
    if sell_promo_active():
        b.row(InlineKeyboardButton(text="⛔ Выключить акцию скупки", callback_data="sellpromo_off"))
    b.row(InlineKeyboardButton(text="📢 Разослать об акциях", callback_data="promo_announce"))
    return text, b.as_markup()


@router.message(F.text == "🔥 Акции")
async def admin_promos(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    text, kb = promo_menu_view()
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "promo_packs")
async def promo_packs_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.message.answer(
        "<b>📦 Управление пакетами</b>\n"
        "❌ — удалить пакет, 🔥 / 🏷 — настроить акцию, либо добавьте новый:",
        reply_markup=packages_admin_kb()
    )
    await callback.answer()


@router.callback_query(F.data == "sellpromo_set")
async def sellpromo_set(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(AdminFSM.sellpromo_rate)
    await callback.message.answer(
        f"💰 <b>Акция на скупку</b>\n{LINE}\n"
        f"Обычный курс: <b>{fmt_gram(base_rate())} ⭐</b> за 1 Gram.\n\n"
        "Введите акционный курс (⭐ за 1 Gram), например 17:"
    )
    await callback.answer()


@router.message(AdminFSM.sellpromo_rate, F.text)
async def sellpromo_rate_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        rate = Decimal(message.text.replace(",", ".").strip())
        if not rate.is_finite() or rate <= 0 or rate > Decimal("100000"):
            raise ValueError
    except Exception:
        await message.answer("⚠️ Введите положительное число, например: 17 или 16.5")
        return
    await state.update_data(sp_rate=str(rate))
    await state.set_state(AdminFSM.sellpromo_note)
    await message.answer(
        "Введите короткое описание акции (например «Повышенный курс до воскресенья»)\n"
        "или отправьте «-», чтобы пропустить:"
    )


@router.message(AdminFSM.sellpromo_note, F.text)
async def sellpromo_note_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    note = message.text.strip()
    if note == "-":
        note = ""
    d = await state.get_data()
    data["sell_promo"] = {"active": True, "rate": d["sp_rate"], "note": short(note, 150)}
    save(data)
    await state.clear()
    text, kb = promo_menu_view()
    await message.answer("✅ Акция на скупку включена.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "sellpromo_off")
async def sellpromo_off(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    sp = data.setdefault("sell_promo", {})
    sp["active"] = False
    save(data)
    text, kb = promo_menu_view()
    try:
        await callback.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await callback.answer("Акция на скупку выключена")


@router.callback_query(F.data == "promo_announce")
async def promo_announce(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    text = promo_announcement()
    if not text:
        await callback.answer("Сейчас нет активных акций", show_alert=True)
        return
    start_broadcast(callback.from_user.id, text)
    await callback.answer("Рассылка запущена", show_alert=True)


# ---------- Админ: рассылка ----------

_bg_tasks: set = set()


@router.message(F.text == "📢 Рассылка")
async def admin_broadcast_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminFSM.broadcast)
    active = sum(1 for u in data.get("users", {}).values() if not u.get("blocked"))
    await message.answer(
        f"📢 <b>Рассылка</b>\n{LINE}\n"
        f"Получателей: <b>{active}</b>\n\n"
        "Отправьте сообщение для рассылки — текст, фото или видео (можно с подписью).\n"
        "Для отмены нажмите «« Назад»."
    )


@router.message(AdminFSM.broadcast)
async def admin_broadcast_preview(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    # чистый текст отправляем с форматированием, всё остальное — копированием
    html_text = message.html_text if message.text else None
    await state.update_data(bc_chat=message.chat.id, bc_msg=message.message_id, bc_html=html_text)
    active = sum(1 for u in data.get("users", {}).values() if not u.get("blocked"))

    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(text="✅ Отправить", callback_data="bc_go"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="bc_cancel")
    )
    await message.answer(
        f"📢 <b>Подтверждение рассылки</b>\n{LINE}\n"
        f"Сообщение выше будет отправлено <b>{active}</b> пользователям.\n"
        "Отправить?",
        reply_markup=b.as_markup()
    )


@router.callback_query(F.data == "bc_cancel")
async def admin_broadcast_cancel(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await replace_msg(callback, "❌ Рассылка отменена.")
    await callback.answer()


async def _send_one(uid: int, chat_id: int, msg_id: int, html_text):
    if html_text is not None:
        await bot.send_message(uid, html_text)
    else:
        await bot.copy_message(uid, chat_id, msg_id)


async def run_broadcast(admin_id: int, chat_id: int, msg_id: int, html_text):
    users = data.get("users", {})
    targets = [uid for uid, u in users.items() if not u.get("blocked")]
    ok = failed = blocked = 0
    for uid in targets:
        try:
            try:
                await _send_one(int(uid), chat_id, msg_id, html_text)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                await _send_one(int(uid), chat_id, msg_id, html_text)
            ok += 1
        except TelegramForbiddenError:
            users[uid]["blocked"] = True
            blocked += 1
        except Exception as e:
            logger.warning("Рассылка: ошибка для %s: %s", uid, e)
            failed += 1
        await asyncio.sleep(0.06)   # мягкий лимит скорости
    save(data)
    try:
        await bot.send_message(
            admin_id,
            f"✅ <b>Рассылка завершена</b>\n{LINE}\n"
            f"📨 Доставлено: <b>{ok}</b>\n"
            f"🚫 Заблокировали бота: <b>{blocked}</b>\n"
            f"⚠️ Ошибок: <b>{failed}</b>"
        )
    except Exception:
        pass


def start_broadcast(admin_id: int, html_text: str):
    """Запускает рассылку готового HTML-текста всем пользователям в фоне."""
    task = asyncio.create_task(run_broadcast(admin_id, 0, 0, html_text))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


@router.callback_query(F.data == "bc_go")
async def admin_broadcast_go(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    d = await state.get_data()
    if not d.get("bc_msg"):
        await callback.answer("Сессия устарела. Начните рассылку заново.", show_alert=True)
        await state.clear()
        return
    await state.clear()
    await replace_msg(callback, "🚀 <b>Рассылка запущена.</b> По завершении пришлю отчёт.")
    task = asyncio.create_task(
        run_broadcast(callback.from_user.id, d["bc_chat"], d["bc_msg"], d.get("bc_html"))
    )
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    await callback.answer()


# ---------- Проверка подписки ----------

@router.callback_query(F.data == "check_sub")
async def check_sub(callback: CallbackQuery):
    uid = callback.from_user.id
    _sub_cache.pop(uid, None)
    if await is_subscribed(uid) is False:
        await callback.answer("Подписка не найдена. Подпишитесь на канал и повторите.", show_alert=True)
        return
    await replace_msg(
        callback,
        f"✅ <b>Подписка подтверждена</b>\n{LINE}\n"
        "Добро пожаловать! Выберите нужный раздел в меню ниже.",
        reply_markup=main_kb(uid)
    )
    await callback.answer()


# ====================== ПОЖЕРТВОВАНИЯ ======================

def donation_ranking() -> list:
    """Список доноров по убыванию суммы."""
    agg = {}
    for d in data.get("donations", []):
        uid = d.get("user_id")
        a = agg.setdefault(uid, {"user_id": uid, "name": "", "username": "", "total": 0, "count": 0})
        a["total"] += int(d.get("amount", 0))
        a["count"] += 1
        a["name"] = d.get("name") or a["name"]
        a["username"] = d.get("username") or a["username"]
    return sorted(agg.values(), key=lambda x: -x["total"])


def donor_label(a) -> str:
    # @username пишем без тегов — так он остаётся кликабельным
    if a.get("username"):
        return f"@{esc(a['username'])}"
    return f"<b>{esc(a.get('name') or 'Аноним')}</b>"


def donation_top_text(viewer_id: int) -> str:
    head = f"🏆 <b>Топ пожертвований</b>\n{LINE}\n"
    ranking = donation_ranking()
    if not ranking:
        return head + "Пока никто не пожертвовал. Станьте первым! 💝"
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    for i, a in enumerate(ranking[:10], 1):
        lines.append(f"{medals.get(i, f'{i}.')} {donor_label(a)} — <b>{a['total']} ⭐</b>")
    total = sum(a["total"] for a in ranking)
    text = head + "\n".join(lines)
    text += f"\n\n💰 Всего собрано: <b>{total} ⭐</b> · участников: <b>{len(ranking)}</b>"
    for place, a in enumerate(ranking, 1):
        if a["user_id"] == viewer_id:
            text += f"\n👤 Ваше место: <b>#{place}</b> — {a['total']} ⭐"
            break
    return text


def donate_prompt_kb():
    b = InlineKeyboardBuilder()
    b.row(*[InlineKeyboardButton(text=f"{n} ⭐", callback_data=f"don_{n}") for n in (500, 1000, 2500, 5000)])
    return b.as_markup()


def donate_prompt_text() -> str:
    return (
        f"💝 <b>Поддержать автора</b>\n{LINE}\n"
        "Вы можете пожертвовать любую сумму в Telegram Stars ⭐ — это помогает развивать сервис.\n"
        "Самые щедрые участники попадают в «🏆 Топ донатов» вместе с вашим именем.\n\n"
        "Введите сумму в ⭐ или выберите вариант ниже:"
    )


async def send_donate_invoice(user, amount: int) -> bool:
    payload = "d_" + uuid.uuid4().hex[:16]
    data.setdefault("pending_donates", {})[payload] = {
        "user_id": user.id, "amount": amount, "time": int(time.time())
    }
    save(data)
    try:
        await bot.send_invoice(
            chat_id=user.id,
            title="Пожертвование",
            description=f"Поддержка проекта: {amount} ⭐",
            payload=payload,
            currency="XTR",
            prices=[LabeledPrice(label="Пожертвование", amount=amount)],
            provider_token="",
        )
        return True
    except Exception as e:
        logger.exception("send_invoice (donate) failed")
        data["pending_donates"].pop(payload, None)
        save(data)
        await bot.send_message(user.id, f"⚠️ Не удалось создать счёт. Попробуйте позже.\n<code>{esc(e)}</code>")
        return False


async def handle_donation_payment(message: Message, pay):
    user = message.from_user
    data.setdefault("pending_donates", {}).pop(pay.invoice_payload, None)
    amount = int(pay.total_amount)
    data.setdefault("donations", []).append({
        "id": uuid.uuid4().hex[:8],
        "user_id": user.id,
        "name": user.full_name,
        "username": user.username or "",
        "amount": amount,
        "time": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M"),
    })
    save(data)

    place, mine = None, amount
    for i, a in enumerate(donation_ranking(), 1):
        if a["user_id"] == user.id:
            place, mine = i, a["total"]
            break

    text = (
        f"💝 <b>Благодарим за поддержку!</b>\n{LINE}\n"
        f"Вы пожертвовали: <b>{amount} ⭐</b>\n"
        f"Ваш общий вклад: <b>{mine} ⭐</b>\n"
    )
    if place:
        text += f"Место в топе: <b>#{place}</b>\n"
    text += "\nСписок лучших — в разделе «🏆 Топ донатов»."
    await message.answer(text, reply_markup=main_kb(user.id))

    uname = f"@{esc(user.username)}" if user.username else "нет"
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(
                aid,
                f"💝 <b>Новое пожертвование</b>\n{LINE}\n"
                f"👤 {esc(user.full_name)} ({uname})\n"
                f"🆔 <code>{user.id}</code>\n"
                f"⭐ Сумма: <b>{amount}</b>"
            )
        except Exception:
            pass


@router.message(F.text == "💝 Пожертвовать")
async def donate_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(DonateFSM.amount)
    await message.answer(donate_prompt_text(), reply_markup=donate_prompt_kb())


@router.callback_query(F.data == "donate_open")
async def donate_open(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(DonateFSM.amount)
    await callback.message.answer(donate_prompt_text(), reply_markup=donate_prompt_kb())
    await callback.answer()


@router.callback_query(F.data.regexp(r"^don_\d+$"))
async def donate_preset(callback: CallbackQuery, state: FSMContext):
    amount = int(callback.data[4:])
    if amount < DONATE_MIN:
        await callback.answer("Недопустимая сумма", show_alert=True)
        return
    await state.clear()
    if await send_donate_invoice(callback.from_user, amount):
        await callback.message.answer(f"🧾 Счёт на <b>{amount} ⭐</b> создан. Оплатите его выше ⬆️")
    await callback.answer()


@router.message(DonateFSM.amount, F.text)
async def donate_amount(message: Message, state: FSMContext):
    try:
        amount = int(message.text.strip())
    except Exception:
        await message.answer("⚠️ Введите целое число, например: 25")
        return
    if amount < DONATE_MIN:
        await message.answer(f"⚠️ Минимальная сумма — {DONATE_MIN} ⭐. Введите ещё раз:")
        return
    await state.clear()
    if await send_donate_invoice(message.from_user, amount):
        await message.answer(f"🧾 Счёт на <b>{amount} ⭐</b> создан. Оплатите его выше ⬆️")


@router.message(F.text == "🏆 Топ донатов")
async def donate_top(message: Message):
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="💝 Пожертвовать", callback_data="donate_open"))
    await message.answer(donation_top_text(message.from_user.id), reply_markup=b.as_markup())


# ---------- Помощник: узнать ID премиум-эмодзи (только админ) ----------
# Должен быть последним обработчиком сообщений.

@router.message(F.entities)
async def emoji_id_helper(message: Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    lines = []
    for e in message.entities or []:
        if e.type == "custom_emoji" and e.custom_emoji_id:
            char = e.extract_from(message.text or "")
            lines.append(f'"{char}": "{e.custom_emoji_id}",')
    if not lines:
        return
    await message.answer(
        f"🧩 <b>ID премиум-эмодзи</b>\n{LINE}\n"
        "Вставьте эти строки в <code>CUSTOM_EMOJI</code> в начале файла бота:\n\n"
        f"<code>{esc(chr(10).join(lines))}</code>"
    )


# ====================== ЗАПУСК ======================

async def main():
    print("=" * 50)
    print("NyxGram Exchange Bot starting...")
    print("=" * 50)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        print("Webhook удалён")
    except Exception as e:
        print(f"Webhook: {e}")

    me = await bot.get_me()
    print(f"Бот: @{me.username} (id={me.id})")
    if SUB_REQUIRED:
        try:
            m = await bot.get_chat_member(REQUIRED_CHANNEL, me.id)
            st = str(getattr(m.status, "value", m.status))
            if st not in ("administrator", "creator"):
                print(f"⚠️ Бот НЕ администратор {REQUIRED_CHANNEL} (статус: {st}) — проверка подписки может не работать")
            else:
                print(f"Проверка подписки на {REQUIRED_CHANNEL}: OK")
        except Exception as e:
            print(f"⚠️ Не удалось проверить доступ к {REQUIRED_CHANNEL}: {e}")
    print("Polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
