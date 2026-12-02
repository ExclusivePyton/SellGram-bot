import asyncio
import json
import logging
import time
import uuid
from decimal import Decimal
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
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
ADMIN_IDS = [1780244725]          # свой NyxGram ID (узнай через /myid)
ADMIN_USERNAME = "IMPERATOR"     # куда слать Gram при продаже
# =======================================================

logging.basicConfig(level=logging.WARNING)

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
bot = Bot(token=BOT_TOKEN, session=session, parse_mode=ParseMode.HTML)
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


def main_kb(uid: int) -> ReplyKeyboardMarkup:
    b = ReplyKeyboardBuilder()
    b.row(KeyboardButton(text="🛒 Купить Gram"), KeyboardButton(text="💰 Продать Gram"))
    b.row(KeyboardButton(text="⭐ Отзывы"), KeyboardButton(text="📊 Курс"))
    if is_admin(uid):
        b.row(KeyboardButton(text="🛠 Админ"))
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


def stars_kb():
    b = InlineKeyboardBuilder()
    for i in range(1, 6):
        b.add(InlineKeyboardButton(text="⭐" * i, callback_data=f"rate_{i}"))
    b.adjust(5)
    return b.as_markup()


class BuyFSM(StatesGroup):
    qty = State()
    wallet = State()


class SellFSM(StatesGroup):
    amount = State()
    proof = State()


class ReviewFSM(StatesGroup):
    text = State()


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


@router.message(F.text == "📊 Курс")
async def show_rate(message: Message):
    await message.answer(
        f"<b>Текущий курс</b>\n"
        f"1 Gram ≈ <b>{data['stars_per_gram']}</b> ⭐\n"
        f"Мин. продажа: {data['min_sell']} Gram"
    )


@router.message(F.text == "⭐ Отзывы")
async def show_reviews(message: Message):
    reviews = data.get("reviews", [])[-10:]
    if not reviews:
        await message.answer("Отзывов пока нет.")
        return
    text = "<b>⭐ Последние отзывы:</b>\n\n"
    for r in reversed(reviews):
        stars = "⭐" * int(r.get("stars", 5))
        name = r.get("name", "Аноним")
        text += f"{stars} <b>{name}</b>\n{r.get('text', '')}\n\n"
    await message.answer(text)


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
    await state.update_data(pkg_key=key, gram=pkg["gram"], price=int(pkg["stars"]))
    await state.set_state(BuyFSM.qty)
    await callback.message.edit_text(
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
        await message.answer("Оплатите счёт выше ⬆️")
    except Exception as e:
        await message.answer(f"Ошибка счёта: {e}")
        await state.clear()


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
        "created": int(time.time())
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
    await state.set_state(SellFSM.proof)

    await message.answer(
        f"Вы продаёте <b>{amount} Gram</b> ≈ <b>{stars} ⭐</b>\n\n"
        f"➡️ Переведите <b>{amount} Gram</b> на аккаунт:\n"
        f"<b>@{ADMIN_USERNAME}</b>\n\n"
        "После перевода пришлите хеш / скрин / подтверждение:"
    )


@router.message(SellFSM.proof)
async def sell_proof(message: Message, state: FSMContext):
    proof = message.text or message.caption or "—"
    d = await state.get_data()
    user = message.from_user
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
        "wallet": proof,
        "status": "pending",
        "created": int(time.time())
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
        f"Доказательство:\n<code>{proof}</code>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, reply_markup=kb.as_markup())
        except Exception:
            pass

    await message.answer("✅ Заявка отправлена. Ожидайте проверки.", reply_markup=main_kb(user.id))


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

    await callback.message.edit_text(callback.message.html_text + "\n\n✅ <b>ПРИНЯТО</b>")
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

    await callback.message.edit_text(callback.message.html_text + "\n\n❌ <b>ОТКЛОНЕНО</b>")
    await callback.answer("Отклонено")


@router.message(F.text & ~F.text.startswith("/"))
async def maybe_review(message: Message, state: FSMContext):
    waiting = data.get("waiting_review", {})
    uid = str(message.from_user.id)
    if uid not in waiting:
        return

    text = (message.text or "").strip()
    if len(text) < 3:
        await message.answer("Напишите чуть подробнее:")
        return

    await state.update_data(review_text=text)
    del data["waiting_review"][uid]
    save(data)

    await message.answer("Спасибо! Оцените от 1 до 5 звёзд:", reply_markup=stars_kb())


@router.callback_query(F.data.startswith("rate_"))
async def rate_review(callback: CallbackQuery, state: FSMContext):
    stars = int(callback.data[5:])
    d = await state.get_data()
    await state.clear()

    review = {
        "name": callback.from_user.full_name,
        "username": callback.from_user.username or "",
        "text": d.get("review_text", ""),
        "stars": stars,
        "time": int(time.time())
    }
    data.setdefault("reviews", []).append(review)
    data["reviews"] = data["reviews"][-50:]
    save(data)

    await callback.message.edit_text("✅ Отзыв сохранён. Спасибо!")
    await callback.answer()


@router.callback_query(F.data == "cancel")
async def cancel_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Отменено.")
    await callback.answer()


@router.message(F.text == "🛠 Админ")
async def admin_menu(message: Message):
    if not is_admin(message.from_user.id):
        return
    pending = sum(1 for a in data["apps"] if a["status"] == "pending")
    await message.answer(
        f"<b>🛠 Админ</b>\n"
        f"Курс: {data['stars_per_gram']} ⭐\n"
        f"Ожидают: <b>{pending}</b>\n\n"
        "/balance — баланс звёзд\n"
        "/pending — заявки\n"
        "/setrate 16.5 — сменить курс\n"
        "/myid — твой ID"
    )


@router.message(Command("pending"))
async def cmd_pending(message: Message):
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


@router.message(Command("balance"))
async def cmd_balance(message: Message):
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


@router.message(Command("setrate"))
async def cmd_setrate(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Пример: /setrate 16.2")
        return
    try:
        rate = Decimal(parts[1].replace(",", "."))
        if rate <= 0:
            raise ValueError
        data["stars_per_gram"] = str(rate)
        save(data)
        await message.answer(f"✅ Курс: 1 Gram = <b>{rate}</b> ⭐")
    except Exception:
        await message.answer("Неверное число")


async def main():
    await dp.start_polling(bot, drop_pending_updates=True)


if __name__ == "__main__":
    asyncio.run(main())
