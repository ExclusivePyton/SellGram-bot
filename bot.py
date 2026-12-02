import asyncio
import json
import logging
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
from aiogram.filters import Command, CommandStart, Filter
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
BOT_TOKEN = "1780244910:3w76BfhKvSndL_bnKWL8M3SZNLXQfZFWELE"
ADMIN_IDS = [1780244725]
ADMIN_USERNAME = "IMPERATOR"
SUPPORT_USERNAME = "IMPERATOR"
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
    "waiting_review": {}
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


def load():
    if DATA_FILE.exists():
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    save(DEFAULT_DATA)
    return DEFAULT_DATA.copy()


def save(d):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


data = load()


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


class InReview(Filter):
    async def __call__(self, message: Message) -> bool:
        return str(message.from_user.id) in data.get("waiting_review", {})


def main_kb(uid: int) -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="🛒 Купить Gram"), KeyboardButton(text="💰 Продать Gram"))
    b.row(KeyboardButton(text="⭐ Отзывы"), KeyboardButton(text="🆘 Поддержка"))
    if is_admin(uid):
        b.row(KeyboardButton(text="🛠 Админ"))
    return b.as_markup(resize_keyboard=True)


def admin_kb() -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="⭐ Баланс"), KeyboardButton(text="📥 Заявки"))
    b.row(KeyboardButton(text="💱 Сменить курс"), KeyboardButton(text="📦 Пакеты"))
    b.row(KeyboardButton(text="🆔 Мой ID"), KeyboardButton(text="« Назад"))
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
    b.row(
        InlineKeyboardButton(text="✅ Перевел", callback_data="sell_done"),
        InlineKeyboardButton(text="❌ Отменить", callback_data="cancel")
    )
    return b.as_markup()


class BuyFSM(StatesGroup):
    qty = State()
    waiting_pay = State()   # после отправки счёта — ждём оплату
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


async def try_delete(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


# ====================== ОСНОВНЫЕ ======================

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        f"👋 <b>NyxGram Exchange</b>\n"
        f"Курс: 1 Gram ≈ <b>{data['stars_per_gram']}</b> ⭐\n\n"
        "Выберите действие кнопками внизу:",
        reply_markup=main_kb(message.from_user.id)
    )


@router.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Твой ID:\n<code>{message.from_user.id}</code>")


@router.message(F.text == "🆘 Поддержка")
async def support(message: Message):
    await message.answer(
        f"🆘 <b>Техподдержка</b>\n\n"
        f"По всем вопросам пишите: @{SUPPORT_USERNAME}"
    )


@router.message(F.text == "⭐ Отзывы")
async def show_reviews(message: Message):
    reviews = data.get("reviews", [])[-15:]
    if not reviews:
        await message.answer("Отзывов пока нет.")
        return

    await message.answer("<b>⭐ Последние отзывы:</b>")

    for r in reversed(reviews):
        stars = "⭐" * int(r.get("stars", 5))
        name = r.get("name", "Аноним")
        dt = r.get("date", "")
        rid = r.get("id", "")
        text = f"{stars} <b>{name}</b>"
        if dt:
            text += f" <i>({dt})</i>"
        text += f"\n{r.get('text', '')}"

        kb = None
        if r.get("user_id") == message.from_user.id and rid:
            b = InlineKeyboardBuilder()
            b.row(
                InlineKeyboardButton(text="✏️ Изменить", callback_data=f"redit_{rid}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"rdel_{rid}")
            )
            kb = b.as_markup()

        await message.answer(text, reply_markup=kb)


@router.message(F.text == "« Назад")
async def back_main(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню:", reply_markup=main_kb(message.from_user.id))


# ====================== ПОКУПКА ======================

@router.message(F.text == "🛒 Купить Gram")
async def buy_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("<b>🛒 Выберите пакет:</b>", reply_markup=packages_kb())


@router.callback_query(F.data.startswith("pkg_"))
async def buy_choose_pkg(callback: CallbackQuery, state: FSMContext):
    key = callback.data[4:]
    pkg = data["packages"].get(key)
    if not pkg:
        await callback.answer("Пакет не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(pkg_key=key, gram=pkg["gram"], price=int(pkg["stars"]))
    await state.set_state(BuyFSM.qty)

    # Новое сообщение, не редактируем старое
    await callback.message.answer(
        f"Пакет: <b>{pkg['gram']} Gram</b> за {pkg['stars']} ⭐\n\n"
        "Сколько таких пакетов купить? (1–20)"
    )
    await callback.answer()


@router.message(BuyFSM.qty)
async def buy_qty(message: Message, state: FSMContext):
    try:
        qty = int(message.text.strip())
        if not 1 <= qty <= 20:
            raise ValueError
    except Exception:
        await message.answer("Введите число от 1 до 20:")
        return

    d = await state.get_data()
    if not d.get("price"):
        await state.clear()
        await message.answer("Сессия устарела. Нажмите «🛒 Купить Gram» заново.")
        return

    total_stars = d["price"] * qty
    total_gram = str(Decimal(d["gram"]) * qty)

    await state.update_data(qty=qty, total_stars=total_stars, total_gram=total_gram)

    prices = [LabeledPrice(label=f"{total_gram} Gram", amount=total_stars)]
    try:
        await bot.send_invoice(
            chat_id=message.from_user.id,
            title=f"Покупка {total_gram} Gram",
            description=f"{qty} × {d['gram']} Gram",
            payload=f"buy_{message.from_user.id}_{int(time.time())}",
            currency="XTR",
            prices=prices,
            provider_token="",
        )
        # ВАЖНО: уходим из состояния qty, чтобы больше не просило число
        await state.set_state(BuyFSM.waiting_pay)
        await message.answer(
            "Оплатите счёт выше ⬆️\n"
            "После оплаты бот продолжит автоматически."
        )
    except Exception as e:
        await message.answer(f"Ошибка счёта: {e}")
        await state.clear()


@router.message(BuyFSM.waiting_pay)
async def waiting_pay_msg(message: Message, state: FSMContext):
    # Любой текст пока ждём оплату — просто напоминаем
    await message.answer("Сначала оплатите счёт выше. После оплаты бот сам продолжит.")


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_payment(message: Message, state: FSMContext):
    pay = message.successful_payment
    d = await state.get_data()

    total_gram = d.get("total_gram", "?")
    total_stars = pay.total_amount
    user = message.from_user

    app_id = str(uuid.uuid4())[:8]
    app = {
        "id": app_id,
        "type": "buy",
        "user_id": user.id,
        "username": user.username or "",
        "name": user.full_name,
        "gram": total_gram,
        "stars": total_stars,
        "wallet": "",
        "status": "pending",
        "created": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M")
    }
    data["apps"].append(app)
    save(data)

    await state.set_state(BuyFSM.wallet)
    await state.update_data(app_id=app_id, total_gram=total_gram, total_stars=total_stars)

    await message.answer(
        f"✅ Оплачено <b>{total_stars} ⭐</b>\n"
        f"К получению: <b>{total_gram} Gram</b>\n\n"
        "Пришлите ваш TON-кошелёк (UQ... / EQ...):"
    )


@router.message(BuyFSM.wallet)
async def buy_wallet(message: Message, state: FSMContext):
    wallet = (message.text or "").strip()
    if not (wallet.startswith(("UQ", "EQ")) and len(wallet) > 40):
        await message.answer("Неверный кошелёк. Пришлите ещё раз:")
        return

    d = await state.get_data()
    app_id = d.get("app_id")
    await state.clear()

    for a in data["apps"]:
        if a["id"] == app_id:
            a["wallet"] = wallet
            break
    save(data)

    user = message.from_user
    uname = f"@{user.username}" if user.username else "нет"
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Принять", callback_data=f"acc_{app_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej_{app_id}")
    )

    text = (
        f"🛒 <b>Заявка на покупку</b> #{app_id}\n"
        f"От: {user.full_name} ({uname})\n"
        f"ID: <code>{user.id}</code>\n"
        f"Gram: <b>{d.get('total_gram')}</b>\n"
        f"Звёзды: {d.get('total_stars')}\n"
        f"Кошелёк: <code>{wallet}</code>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception:
            pass

    await message.answer("✅ Заявка создана. Ожидайте выдачи Gram.", reply_markup=main_kb(user.id))


# ====================== ПРОДАЖА ======================

@router.message(F.text == "💰 Продать Gram")
async def sell_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(SellFSM.amount)
    await message.answer(
        f"<b>💰 Продажа Gram</b>\n"
        f"Мин: {data['min_sell']} Gram\n"
        f"Курс: 1 ≈ {data['stars_per_gram']} ⭐\n\n"
        "Сколько Gram продаёте?"
    )


@router.message(SellFSM.amount)
async def sell_amount(message: Message, state: FSMContext):
    try:
        amount = Decimal(message.text.replace(",", ".").strip())
        if amount < Decimal(data["min_sell"]):
            await message.answer(f"Минимум {data['min_sell']} Gram")
            return
    except Exception:
        await message.answer("Введите число:")
        return

    stars = int(amount * Decimal(data["stars_per_gram"]))
    await state.update_data(amount=str(amount), stars=stars)
    await state.set_state(SellFSM.confirm)

    await try_delete(message)

    text = (
        f"Вы продаёте <b>{amount} Gram</b> ≈ <b>{stars} ⭐</b>\n\n"
        f"➡️ Переведите <b>{amount} Gram</b> пользователю:\n"
        f"<b>@{ADMIN_USERNAME}</b>\n\n"
        f"После перевода нажмите кнопку ниже:"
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

    uname = f"@{user.username}" if user.username else "нет"
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Принять", callback_data=f"acc_{app_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej_{app_id}")
    )

    text = (
        f"💰 <b>Заявка на продажу</b> #{app_id}\n"
        f"От: {user.full_name} ({uname})\n"
        f"ID: <code>{user.id}</code>\n"
        f"Gram: <b>{d['amount']}</b>\n"
        f"Звёзды: ≈ {d['stars']}\n"
        f"Статус: пользователь нажал «Перевел»"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception:
            pass

    try:
        await callback.message.edit_text("✅ Заявка отправлена. Ожидайте проверки.")
    except Exception:
        await callback.message.answer("✅ Заявка отправлена. Ожидайте проверки.", reply_markup=main_kb(user.id))
    await callback.answer()


# ====================== ОТМЕНА ======================

@router.callback_query(F.data == "cancel")
async def cancel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        try:
            await callback.message.edit_text("Отменено.")
        except Exception:
            pass
    await callback.answer("Отменено")


# ====================== ПРИНЯТЬ / ОТКЛОНИТЬ ======================

@router.callback_query(F.data.startswith("acc_"))
async def accept_app(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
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
    except Exception:
        pass

    try:
        await callback.message.edit_text(callback.message.html_text + "\n\n✅ <b>ПРИНЯТО</b>")
    except Exception:
        pass
    await callback.answer("Принято")


@router.callback_query(F.data.startswith("rej_"))
async def reject_app(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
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
    except Exception:
        pass

    try:
        await callback.message.edit_text(callback.message.html_text + "\n\n❌ <b>ОТКЛОНЕНО</b>")
    except Exception:
        pass
    await callback.answer("Отклонено")


# ====================== ОТЗЫВЫ ======================

@router.message(InReview(), F.text)
async def review_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("Напишите чуть подробнее:")
        return

    uid = str(message.from_user.id)
    await state.update_data(review_text=text)
    if uid in data.get("waiting_review", {}):
        del data["waiting_review"][uid]
        save(data)

    await message.answer("Спасибо! Оцените от 1 до 5 звёзд:", reply_markup=stars_kb())


@router.callback_query(F.data.startswith("rate_"))
async def rate_review(callback: CallbackQuery, state: FSMContext):
    stars = int(callback.data[5:])
    d = await state.get_data()
    await state.clear()

    edit_id = d.get("edit_review_id")
    if edit_id:
        for r in data.get("reviews", []):
            if r.get("id") == edit_id and r.get("user_id") == callback.from_user.id:
                r["text"] = d.get("review_text", r.get("text", ""))
                r["stars"] = stars
                r["date"] = datetime.now().strftime("%d.%m.%Y %H:%M")
                break
        save(data)
        await callback.message.edit_text("✅ Отзыв обновлён!")
        await callback.answer()
        return

    review = {
        "id": str(uuid.uuid4())[:8],
        "user_id": callback.from_user.id,
        "name": callback.from_user.full_name,
        "username": callback.from_user.username or "",
        "text": d.get("review_text", ""),
        "stars": stars,
        "time": int(time.time()),
        "date": datetime.now().strftime("%d.%m.%Y %H:%M")
    }
    data.setdefault("reviews", []).append(review)
    data["reviews"] = data["reviews"][-50:]
    save(data)

    await callback.message.edit_text("✅ Отзыв сохранён. Спасибо!")
    await callback.answer()


@router.callback_query(F.data.startswith("rdel_"))
async def review_delete(callback: CallbackQuery):
    rid = callback.data[5:]
    reviews = data.get("reviews", [])
    new_list = [r for r in reviews if not (r.get("id") == rid and r.get("user_id") == callback.from_user.id)]
    if len(new_list) == len(reviews):
        await callback.answer("Нельзя удалить чужой отзыв", show_alert=True)
        return
    data["reviews"] = new_list
    save(data)
    try:
        await callback.message.delete()
    except Exception:
        await callback.message.edit_text("🗑 Отзыв удалён")
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("redit_"))
async def review_edit_start(callback: CallbackQuery, state: FSMContext):
    rid = callback.data[6:]
    review = next((r for r in data.get("reviews", []) if r.get("id") == rid and r.get("user_id") == callback.from_user.id), None)
    if not review:
        await callback.answer("Отзыв не найден", show_alert=True)
        return
    await state.update_data(edit_review_id=rid)
    await state.set_state(ReviewEditFSM.text)
    await callback.message.answer(
        f"Текущий текст:\n<i>{review.get('text', '')}</i>\n\n"
        "Напишите новый текст отзыва:"
    )
    await callback.answer()


@router.message(ReviewEditFSM.text)
async def review_edit_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("Слишком короткий текст. Напишите ещё раз:")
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
        f"Курс: {data['stars_per_gram']} ⭐\n"
        f"Ожидают заявок: <b>{pending}</b>\n"
        f"Пакетов: {len(data['packages'])}",
        reply_markup=admin_kb()
    )


@router.message(F.text == "⭐ Баланс")
async def admin_balance(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        from aiogram.methods.base import TelegramMethod
        class GetMyStarBalance(TelegramMethod[dict]):
            __api_method__ = "getMyStarBalance"
            __returning__ = dict
        result = await bot(GetMyStarBalance())
        amount = result.get("amount") or (result.get("result") or {}).get("amount") or "?"
        await message.answer(f"⭐ Баланс бота: <b>{amount}</b>")
    except Exception as e:
        await message.answer(f"Ошибка баланса:\n<code>{e}</code>")


@router.message(F.text == "📥 Заявки")
async def admin_pending(message: Message):
    if not is_admin(message.from_user.id):
        return
    pending = [a for a in data["apps"] if a["status"] == "pending"]
    if not pending:
        await message.answer("Нет ожидающих заявок.")
        return
    for a in pending[-12:]:
        uname = f"@{a['username']}" if a["username"] else "нет"
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="✅", callback_data=f"acc_{a['id']}"),
            InlineKeyboardButton(text="❌", callback_data=f"rej_{a['id']}")
        )
        await message.answer(
            f"#{a['id']} | {a['type']}\n"
            f"{a['name']} ({uname})\n"
            f"{a['gram']} Gram | {a['stars']} ⭐\n"
            f"<code>{a.get('wallet', '')}</code>",
            reply_markup=kb.as_markup()
        )


@router.message(F.text == "💱 Сменить курс")
async def admin_rate_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminFSM.rate)
    await message.answer(
        f"Текущий курс: <b>{data['stars_per_gram']}</b>\n\n"
        "Введите новый курс (например 16.2):"
    )


@router.message(AdminFSM.rate)
async def admin_rate_set(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        rate = Decimal(message.text.replace(",", ".").strip())
        if rate <= 0:
            raise ValueError
        data["stars_per_gram"] = str(rate)
        save(data)
        await state.clear()
        await message.answer(f"✅ Курс: 1 Gram = <b>{rate}</b> ⭐", reply_markup=admin_kb())
    except Exception:
        await message.answer("Неверное число. Попробуйте ещё раз:")


@router.message(F.text == "🆔 Мой ID")
async def admin_myid(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(f"Твой ID:\n<code>{message.from_user.id}</code>")


@router.message(F.text == "📦 Пакеты")
async def admin_packages(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "<b>📦 Управление пакетами</b>\n"
        "Нажмите на пакет чтобы удалить, или добавьте новый:",
        reply_markup=packages_admin_kb()
    )


@router.callback_query(F.data.startswith("delpack_"))
async def del_package(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    key = callback.data[8:]
    if key in data["packages"]:
        del data["packages"][key]
        save(data)
        await callback.answer("Удалено")
    await callback.message.edit_text(
        "<b>📦 Управление пакетами</b>",
        reply_markup=packages_admin_kb()
    )


@router.callback_query(F.data == "addpack")
async def add_pack_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminFSM.pack_key)
    await callback.message.answer(
        "Введите ключ пакета (латиницей, например <code>buy_25</code>):"
    )
    await callback.answer()


@router.message(AdminFSM.pack_key)
async def add_pack_key(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    key = message.text.strip().lower().replace(" ", "_")
    if not key.startswith("buy_"):
        key = "buy_" + key
    await state.update_data(new_key=key)
    await state.set_state(AdminFSM.pack_gram)
    await message.answer("Сколько Gram в пакете? (например 25):")


@router.message(AdminFSM.pack_gram)
async def add_pack_gram(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        gram = Decimal(message.text.replace(",", ".").strip())
        if gram <= 0:
            raise ValueError
    except Exception:
        await message.answer("Введите положительное число:")
        return
    await state.update_data(new_gram=str(gram))
    await state.set_state(AdminFSM.pack_stars)
    await message.answer("Сколько звёзд стоит пакет? (целое число):")


@router.message(AdminFSM.pack_stars)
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
        f"✅ Пакет добавлен:\n<code>{key}</code> → {gram} Gram за {stars} ⭐",
        reply_markup=admin_kb()
    )


@router.callback_query(F.data == "admin_back")
async def admin_back_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback.message.delete()
    except Exception:
        await callback.message.edit_text("Админ-панель")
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
