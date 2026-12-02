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
from decimal import Decimal
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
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
ADMIN_REVIEWS_PER_PAGE = 6
# =======================================================

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("bot")

DATA_FILE = Path("data.json")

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


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def esc(v) -> str:
    """Экранирование пользовательского текста для HTML parse mode."""
    return html.escape(str(v if v is not None else ""))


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


# ====================== КЛАВИАТУРЫ ======================

def main_kb(uid: int) -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="🛒 Купить Gram"), KeyboardButton(text="💰 Продать Gram"))
    b.row(KeyboardButton(text="📋 Мои заявки"), KeyboardButton(text="⭐ Отзывы"))
    b.row(KeyboardButton(text="🆘 Поддержка"))
    if is_admin(uid):
        b.row(KeyboardButton(text="🛠 Админ"))
    return b.as_markup(resize_keyboard=True)


def admin_kb() -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="⭐ Баланс"), KeyboardButton(text="📥 Заявки"))
    b.row(KeyboardButton(text="💱 Сменить курс"), KeyboardButton(text="📦 Пакеты"))
    b.row(KeyboardButton(text="🗑 Удалить отзывы"), KeyboardButton(text="🆔 Мой ID"))
    b.row(KeyboardButton(text="« Назад"))
    return b.as_markup(resize_keyboard=True)


def packages_kb():
    b = InlineKeyboardBuilder()
    for key, p in data["packages"].items():
        b.row(InlineKeyboardButton(
            text=f"{p['gram']} Gram — {p['stars']} ⭐",
            callback_data=f"pkg_{key}"
        ))
    b.row(InlineKeyboardButton(text="« Отмена", callback_data="cancel"))
    return b.as_markup()


def packages_admin_kb():
    b = InlineKeyboardBuilder()
    for key, p in data["packages"].items():
        b.row(InlineKeyboardButton(
            text=f"❌ {key}: {p['gram']}g / {p['stars']}⭐",
            callback_data=f"delpack_{key}"
        ))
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
    b.row(InlineKeyboardButton(text=f"👤 Открыть @{ADMIN_USERNAME}", url=f"https://t.me/{ADMIN_USERNAME}"))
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


class ReviewEditFSM(StatesGroup):
    text = State()


# ====================== ОСНОВНЫЕ ======================

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        f"👋 <b>NyxGram Exchange</b>\n"
        f"Курс: 1 Gram ≈ <b>{esc(data['stars_per_gram'])}</b> ⭐\n\n"
        "Выберите действие кнопками внизу:",
        reply_markup=main_kb(message.from_user.id)
    )
    w = data.get("waiting_wallet", {}).get(str(message.from_user.id))
    if w:
        await message.answer(
            f"💳 Вы оплатили <b>{esc(w['gram'])} Gram</b>, но ещё не прислали кошелёк.\n"
            "Пришлите TON-кошелёк (UQ... / EQ...) сообщением:"
        )


@router.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Твой ID:\n<code>{message.from_user.id}</code>")


@router.message(F.text == "🆘 Поддержка")
async def support(message: Message):
    await message.answer(
        f"🆘 <b>Техподдержка</b>\n\n"
        f"По всем вопросам пишите: @{esc(SUPPORT_USERNAME)}"
    )


# ---------- Мои заявки (одним сообщением) ----------

@router.message(F.text == "📋 Мои заявки")
async def my_apps(message: Message):
    uid = message.from_user.id
    apps = [a for a in data.get("apps", []) if a.get("user_id") == uid][-10:]
    if not apps:
        await message.answer("У вас пока нет заявок.")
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
            f"{typ} <b>#{esc(a.get('id'))}</b>\n"
            f"Gram: <b>{esc(a.get('gram'))}</b> | Звёзды: {esc(a.get('stars'))}\n"
            f"Статус: {st}\n"
            f"Дата: {esc(a.get('date', '—'))}"
        )

    await message.answer("<b>📋 Ваши заявки:</b>\n\n" + "\n\n".join(blocks))


# ---------- Отзывы (одним сообщением) ----------

def build_reviews_view(viewer_id: int):
    """Возвращает (text, markup) — все последние отзывы в одном сообщении."""
    reviews = list(reversed(data.get("reviews", [])[-15:]))  # новые сверху
    if not reviews:
        return "Отзывов пока нет.", None

    header = "<b>⭐ Последние отзывы:</b>\n"
    blocks = []
    total = len(header)
    for i, r in enumerate(reviews, 1):
        try:
            stars = "⭐" * max(1, min(5, int(r.get("stars", 5))))
        except Exception:
            stars = "⭐"
        line = f"<b>{i}.</b> {stars} <b>{esc(r.get('name', 'Аноним'))}</b>"
        if r.get("date"):
            line += f" <i>({esc(r['date'])})</i>"
        line += f"\n{esc(short(r.get('text', ''), 200))}"
        # лимит Telegram — 4096 символов
        if total + len(line) + 2 > 3900:
            break
        blocks.append(line)
        total += len(line) + 2

    reviews = reviews[:len(blocks)]
    text = header + "\n" + "\n\n".join(blocks)

    b = InlineKeyboardBuilder()
    has_own = False
    for i, r in enumerate(reviews, 1):
        rid = r.get("id")
        if rid and r.get("user_id") == viewer_id:
            has_own = True
            b.row(
                InlineKeyboardButton(text=f"✏️ Изменить №{i}", callback_data=f"redit_{rid}"),
                InlineKeyboardButton(text=f"🗑 Удалить №{i}", callback_data=f"rdel_{rid}")
            )
    return text, (b.as_markup() if has_own else None)


@router.message(F.text == "⭐ Отзывы")
async def show_reviews(message: Message):
    text, kb = build_reviews_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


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
    await message.answer("<b>🛒 Выберите пакет:</b>", reply_markup=packages_kb())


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
            f"Пакет: <b>{esc(gram)} Gram</b> за <b>{stars} ⭐</b>\n\n"
            "Оплатите счёт выше ⬆️\n"
            "После оплаты бот сразу попросит кошелёк."
        )
    except Exception as e:
        logger.exception("send_invoice failed")
        await callback.message.answer(f"Ошибка счёта: {esc(e)}")
        data["pending_buys"].pop(payload, None)
        save(data)

    await callback.answer()


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    p = q.invoice_payload or ""
    # "buy_..." — старый формат payload (счета, выставленные до обновления)
    if p.startswith("p_") and p not in data.get("pending_buys", {}):
        await q.answer(ok=False, error_message="Счёт устарел. Выберите пакет заново.")
        return
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_payment(message: Message, state: FSMContext):
    """Срабатывает ТОЛЬКО после реальной оплаты звёзд"""
    pay = message.successful_payment
    uid = str(message.from_user.id)

    pb = data.setdefault("pending_buys", {})
    pending = pb.pop(pay.invoice_payload, None) or pb.pop(uid, None) or {}
    d = await state.get_data()

    total_gram = pending.get("gram") or d.get("total_gram") or "?"
    total_stars = pay.total_amount

    # Запоминаем в файле: если бот перезапустится, оплата не потеряется
    data.setdefault("waiting_wallet", {})[uid] = {"gram": total_gram, "stars": total_stars}
    save(data)

    await state.set_state(BuyFSM.wallet)

    await message.answer(
        f"✅ Оплачено <b>{total_stars} ⭐</b>\n"
        f"К получению: <b>{esc(total_gram)} Gram</b>\n\n"
        "Пришлите ваш TON-кошелёк (UQ... / EQ...):"
    )


TON_RE = re.compile(r"^(UQ|EQ)[A-Za-z0-9_\-]{46}$")


@router.message(or_f(StateFilter(BuyFSM.wallet), InWallet()), F.text)
async def buy_wallet(message: Message, state: FSMContext):
    user = message.from_user
    uid = str(user.id)
    wallet = (message.text or "").strip()
    if not TON_RE.match(wallet):
        await message.answer("Неверный кошелёк (должен быть вида UQ... / EQ..., 48 символов). Пришлите ещё раз:")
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
        f"🛒 <b>Заявка на покупку</b> #{app_id}\n"
        f"От: {esc(user.full_name)} ({uname})\n"
        f"ID: <code>{user.id}</code>\n"
        f"Gram: <b>{esc(gram)}</b>\n"
        f"Звёзды: {esc(stars)}\n"
        f"Кошелёк: <code>{esc(wallet)}</code>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s: %s", aid, e)

    await message.answer("✅ Заявка создана. Ожидайте выдачи Gram.", reply_markup=main_kb(user.id))


# ====================== ПРОДАЖА ======================

@router.message(F.text == "💰 Продать Gram")
async def sell_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(SellFSM.amount)
    await message.answer(
        f"<b>💰 Продажа Gram</b>\n"
        f"Мин: {esc(data['min_sell'])} Gram\n"
        f"Курс: 1 ≈ {esc(data['stars_per_gram'])} ⭐\n\n"
        "Сколько Gram продаёте?"
    )


@router.message(SellFSM.amount, F.text)
async def sell_amount(message: Message, state: FSMContext):
    try:
        amount = Decimal(message.text.replace(",", ".").strip())
        if not amount.is_finite():
            raise ValueError
    except Exception:
        await message.answer("Введите число:")
        return

    if amount < Decimal(data["min_sell"]):
        await message.answer(f"Минимум {data['min_sell']} Gram")
        return
    if amount > MAX_SELL_GRAM:
        await message.answer("Слишком большое число. Введите реальную сумму:")
        return

    stars = int(amount * Decimal(data["stars_per_gram"]))
    await state.update_data(amount=str(amount), stars=stars)
    await state.set_state(SellFSM.confirm)

    try:
        await message.delete()
    except Exception:
        pass

    text = (
        f"Вы продаёте <b>{amount} Gram</b> ≈ <b>{stars} ⭐</b>\n\n"
        f"➡️ Переведите <b>{amount} Gram</b> на аккаунт ниже\n"
        f"и нажмите «Перевел»:"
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
        f"💰 <b>Заявка на продажу</b> #{app_id}\n"
        f"От: {esc(user.full_name)} ({uname})\n"
        f"ID: <code>{user.id}</code>\n"
        f"Gram: <b>{esc(d['amount'])}</b>\n"
        f"Звёзды: ≈ {esc(d['stars'])}\n"
        f"Статус: пользователь нажал «Перевел»"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception as e:
            logger.warning("Не удалось уведомить админа %s: %s", aid, e)

    await replace_msg(callback, "✅ Заявка отправлена. Ожидайте проверки.", reply_markup=main_kb(user.id))
    await callback.answer()


# ====================== ОТМЕНА ======================

@router.callback_query(F.data == "cancel")
async def cancel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    drop_user_pending(callback.from_user.id)
    save(data)
    await replace_msg(callback, "Отменено.")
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
            f"✅ Ваша заявка #{app_id} <b>выполнена</b>!\n\n"
            "Напишите текст отзыва:"
        )
    except Exception as e:
        logger.warning("Не удалось уведомить пользователя %s: %s", app["user_id"], e)

    await replace_msg(callback, callback.message.html_text + "\n\n✅ <b>ПРИНЯТО</b>")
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
    save(data)

    try:
        await bot.send_message(app["user_id"], f"❌ Заявка #{app_id} отклонена.")
    except Exception as e:
        logger.warning("Не удалось уведомить пользователя %s: %s", app["user_id"], e)

    await replace_msg(callback, callback.message.html_text + "\n\n❌ <b>ОТКЛОНЕНО</b>")
    await callback.answer("Отклонено")


# ====================== ОТЗЫВЫ ======================

# StateFilter(None): не перехватываем текст, если человек сейчас в другом диалоге
# (ввод суммы, кошелька, редактирование отзыва и т.д.)
@router.message(InReview(), StateFilter(None), F.text)
async def review_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("Напишите чуть подробнее:")
        return
    if len(text) > 1000:
        await message.answer("Слишком длинный отзыв (максимум 1000 символов). Сократите:")
        return

    uid = str(message.from_user.id)
    await state.update_data(review_text=text, edit_review_id=None)
    if uid in data.get("waiting_review", {}):
        del data["waiting_review"][uid]
        save(data)

    await message.answer("Спасибо! Оцените от 1 до 5 звёзд:", reply_markup=stars_kb())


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
        await replace_msg(callback, "✅ Отзыв обновлён. Спасибо!" if found else "Отзыв не найден.")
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
    data["reviews"] = data["reviews"][-50:]
    save(data)

    await replace_msg(callback, "✅ Отзыв сохранён. Спасибо!")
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
    await replace_msg(callback, "🗑 Отзыв удалён.")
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
    await message.answer("Теперь выберите новую оценку:", reply_markup=stars_kb())


# ====================== АДМИН ======================

@router.message(F.text == "🛠 Админ")
async def admin_menu(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    pending = sum(1 for a in data["apps"] if a["status"] == "pending")
    await message.answer(
        f"<b>🛠 Админ-панель</b>\n"
        f"Курс: {esc(data['stars_per_gram'])} ⭐\n"
        f"Ожидают заявок: <b>{pending}</b>\n"
        f"Пакетов: {len(data['packages'])}\n"
        f"Отзывов: {len(data.get('reviews', []))}",
        reply_markup=admin_kb()
    )


@router.message(F.text == "⭐ Баланс")
async def admin_balance(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    try:
        if hasattr(bot, "get_my_star_balance"):
            res = await bot.get_my_star_balance()
            amount = getattr(res, "amount", res)
        else:
            from aiogram.methods.base import TelegramMethod

            class GetMyStarBalance(TelegramMethod[dict]):
                __api_method__ = "getMyStarBalance"
                __returning__ = dict

            result = await bot(GetMyStarBalance())
            amount = result.get("amount") or (result.get("result") or {}).get("amount") or "?"
        await message.answer(f"⭐ Баланс бота: <b>{esc(amount)}</b>")
    except Exception as e:
        await message.answer(f"Ошибка баланса:\n<code>{esc(e)}</code>")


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


@router.message(F.text == "🆔 Мой ID")
async def admin_myid(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(f"Твой ID:\n<code>{message.from_user.id}</code>")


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
        uname = f" @{esc(r['username'])}" if r.get("username") else ""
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
        "Нажмите на пакет чтобы удалить, или добавьте новый:",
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

    d = await state.get_data()
    key = d["new_key"]
    gram = d["new_gram"]
    data["packages"][key] = {"gram": gram, "stars": stars}
    save(data)
    await state.clear()

    await message.answer(
        f"✅ Пакет добавлен:\n<code>{esc(key)}</code> → {esc(gram)} Gram за {stars} ⭐",
        reply_markup=admin_kb()
    )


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
    print("Polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
