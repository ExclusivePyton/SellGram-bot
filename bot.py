import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path
from typing import Dict, Any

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
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ====================== НАСТРОЙКИ ======================
BOT_TOKEN = "1780244910:3w76BfhKvSndL_bnKWL8M3SZNLXQfZFWELE"

# Твои user_id в NyxGram (можно несколько)
ADMIN_IDS = [1780244725]

CONFIG_FILE = Path("config.json")

DEFAULT_CONFIG = {
    "stars_per_gram": "15.5",
    "min_sell_gram": "1",
    "buy_packages": {
        "buy_1":   {"gram": "1",   "stars": 16},
        "buy_5":   {"gram": "5",   "stars": 78},
        "buy_10":  {"gram": "10",  "stars": 155},
        "buy_50":  {"gram": "50",  "stars": 760},
        "buy_100": {"gram": "100", "stars": 1500},
    }
}
# =======================================================

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

session = AiohttpSession(api=TelegramAPIServer.from_base("https://nyxgram.new.tg"))
bot = Bot(token=BOT_TOKEN, session=session, parse_mode=ParseMode.HTML)
dp = Dispatcher()
router = Router()
dp.include_router(router)


def load_config() -> Dict[str, Any]:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    save_config(DEFAULT_CONFIG)
    return DEFAULT_CONFIG.copy()


def save_config(cfg: Dict[str, Any]):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


config = load_config()


def get_stars_per_gram() -> Decimal:
    return Decimal(config["stars_per_gram"])


def get_min_sell() -> Decimal:
    return Decimal(config["min_sell_gram"])


def get_packages() -> Dict:
    return config["buy_packages"]


class SellStates(StatesGroup):
    waiting_amount = State()
    waiting_tx = State()


class BuyStates(StatesGroup):
    waiting_wallet = State()


class AdminStates(StatesGroup):
    waiting_new_rate = State()
    waiting_min_sell = State()
    waiting_package_key = State()
    waiting_package_gram = State()
    waiting_package_stars = State()


def main_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="🛒 Купить Gram за ⭐", callback_data="menu_buy"))
    b.row(InlineKeyboardButton(text="💰 Продать Gram за ⭐", callback_data="menu_sell"))
    b.row(InlineKeyboardButton(text="📊 Курс / Инфо", callback_data="menu_info"))
    return b.as_markup()


def buy_packages_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for key, pkg in get_packages().items():
        text = f"{pkg['gram']} Gram → {pkg['stars']} ⭐"
        b.row(InlineKeyboardButton(text=text, callback_data=key))
    b.row(InlineKeyboardButton(text="« Назад", callback_data="back_main"))
    return b.as_markup()


def admin_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="📈 Изменить курс", callback_data="admin_rate"))
    b.row(InlineKeyboardButton(text="📦 Управление пакетами", callback_data="admin_packages"))
    b.row(InlineKeyboardButton(text="🔻 Мин. сумма продажи", callback_data="admin_min_sell"))
    b.row(InlineKeyboardButton(text="⭐ Баланс бота", callback_data="admin_balance"))
    b.row(InlineKeyboardButton(text="🔄 Обновить конфиг", callback_data="admin_reload"))
    b.row(InlineKeyboardButton(text="« Выход", callback_data="back_main"))
    return b.as_markup()


def packages_admin_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for key, pkg in get_packages().items():
        b.row(InlineKeyboardButton(
            text=f"❌ {key}: {pkg['gram']}g / {pkg['stars']}⭐",
            callback_data=f"delpack_{key}"
        ))
    b.row(InlineKeyboardButton(text="➕ Добавить пакет", callback_data="admin_add_package"))
    b.row(InlineKeyboardButton(text="« Назад", callback_data="admin_panel"))
    return b.as_markup()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


@router.message(CommandStart())
async def cmd_start(message: Message):
    text = (
        "👋 <b>NyxGram Exchange</b>\n\n"
        f"Курс: <b>1 Gram ≈ {get_stars_per_gram()} ⭐</b>\n\n"
        "Выберите действие:"
    )
    await message.answer(text, reply_markup=main_menu())


@router.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(
        f"Твой ID в NyxGram:\n<code>{message.from_user.id}</code>\n\n"
        f"Скопируй это число и вставь в ADMIN_IDS в файле bot.py"
    )


@router.message(Command("admin"))
async def admin_cmd(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Нет доступа. Сначала узнай свой ID командой /myid")
        return
    await message.answer(
        f"<b>🛠 Админ-панель</b>\n\n"
        f"Текущий курс: <b>1 Gram = {get_stars_per_gram()} ⭐</b>\n"
        f"Мин. продажа: {get_min_sell()} Gram\n"
        f"Пакетов: {len(get_packages())}",
        reply_markup=admin_menu()
    )


@router.message(Command("balance"))
async def cmd_balance(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        balance = await bot.get_my_star_balance()
        amount = balance.amount
        nano = getattr(balance, "nanostar_amount", 0)
        await message.answer(
            f"<b>⭐ Баланс бота</b>\n\n"
            f"Звёзды: <b>{amount}</b>\n"
            f"Nanostar: {nano}"
        )
    except Exception as e:
        await message.answer(f"Ошибка получения баланса:\n<code>{e}</code>")


@router.message(Command("transactions"))
async def cmd_transactions(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        result = await bot.get_star_transactions(limit=15)
        if not result.transactions:
            await message.answer("Транзакций пока нет.")
            return
        text = "<b>Последние транзакции:</b>\n\n"
        for t in result.transactions:
            amount = t.amount
            date = getattr(t, "date", "—")
            text += f"• <b>{amount} ⭐</b> | {date}\n"
        await message.answer(text)
    except Exception as e:
        await message.answer(f"Ошибка:\n<code>{e}</code>")


@router.callback_query(F.data == "back_main")
async def back_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Главное меню:", reply_markup=main_menu())
    await callback.answer()


@router.callback_query(F.data == "menu_info")
async def menu_info(callback: CallbackQuery):
    text = (
        f"<b>📊 Информация</b>\n\n"
        f"• Курс: 1 Gram ≈ <b>{get_stars_per_gram()} ⭐</b>\n"
        f"• Валюта: <code>XTR</code>\n"
        f"• Мин. продажа: {get_min_sell()} Gram"
    )
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="« Назад", callback_data="back_main"))
    await callback.message.edit_text(text, reply_markup=b.as_markup())
    await callback.answer()


@router.callback_query(F.data == "menu_buy")
async def menu_buy(callback: CallbackQuery):
    await callback.message.edit_text(
        "<b>🛒 Выберите пакет</b>",
        reply_markup=buy_packages_kb()
    )
    await callback.answer()


@router.callback_query(F.data.startswith("buy_"))
async def process_buy(callback: CallbackQuery, state: FSMContext):
    key = callback.data
    packages = get_packages()
    if key not in packages:
        await callback.answer("Пакет не найден", show_alert=True)
        return

    pkg = packages[key]
    stars = int(pkg["stars"])
    gram = pkg["gram"]

    await state.update_data(package=key, gram=gram, stars=stars)

    prices = [LabeledPrice(label=f"{gram} Gram", amount=stars)]

    try:
        await bot.send_invoice(
            chat_id=callback.from_user.id,
            title=f"Покупка {gram} Gram",
            description=f"Вы получите {gram} Gram после оплаты.",
            payload=f"buy_{key}_{callback.from_user.id}",
            currency="XTR",
            prices=prices,
            provider_token="",
        )
        await callback.answer()
    except Exception as e:
        await callback.message.answer(f"Ошибка создания счёта: {e}")
        await callback.answer()


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def successful_payment(message: Message, state: FSMContext):
    payment = message.successful_payment
    data = await state.get_data()
    gram = data.get("gram", "?")
    stars = payment.total_amount
    user = message.from_user

    await state.set_state(BuyStates.waiting_wallet)
    await state.update_data(paid_gram=gram, paid_stars=stars)

    await message.answer(
        f"✅ Оплата прошла!\n"
        f"Сумма: <b>{stars} ⭐</b>\n"
        f"Куплено: <b>{gram} Gram</b>\n\n"
        "Пришлите ваш TON-кошелёк (UQ... или EQ...):"
    )

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"💸 <b>Оплата</b>\n"
                f"От: {user.full_name} (ID <code>{user.id}</code>)\n"
                f"{stars} ⭐ → {gram} Gram\n"
                f"Ожидает кошелёк"
            )
        except:
            pass


@router.message(BuyStates.waiting_wallet)
async def process_wallet(message: Message, state: FSMContext):
    wallet = message.text.strip()
    if not (wallet.startswith(("UQ", "EQ"))) or len(wallet) < 48:
        await message.answer("Неверный формат кошелька. Попробуйте ещё раз:")
        return

    data = await state.get_data()
    gram = data.get("paid_gram")
    stars = data.get("paid_stars")
    user = message.from_user

    await state.clear()
    await message.answer(f"✅ Кошелёк принят: <code>{wallet}</code>\nАдмин отправит Gram.")

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"📬 Кошелёк получен\n"
                f"Пользователь: {user.full_name} (<code>{user.id}</code>)\n"
                f"{gram} Gram за {stars} ⭐\n"
                f"Кошелёк: <code>{wallet}</code>"
            )
        except:
            pass


@router.callback_query(F.data == "menu_sell")
async def menu_sell(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SellStates.waiting_amount)
    await callback.message.edit_text(
        f"<b>💰 Продажа Gram</b>\n\n"
        f"Минимум: <b>{get_min_sell()} Gram</b>\n"
        f"Курс: 1 Gram ≈ {get_stars_per_gram()} ⭐\n\n"
        "Введите количество Gram:"
    )
    await callback.answer()


@router.message(SellStates.waiting_amount)
async def process_sell_amount(message: Message, state: FSMContext):
    try:
        amount = Decimal(message.text.replace(",", ".").strip())
        if amount < get_min_sell():
            await message.answer(f"Минимум {get_min_sell()} Gram")
            return
    except:
        await message.answer("Введите число:")
        return

    stars = int(amount * get_stars_per_gram())
    await state.update_data(sell_amount=str(amount), stars=stars)
    await state.set_state(SellStates.waiting_tx)

    await message.answer(
        f"Продаёте <b>{amount} Gram</b> → ≈ <b>{stars} ⭐</b>\n\n"
        "Пришлите хеш транзакции или информацию о переводе:"
    )


@router.message(SellStates.waiting_tx)
async def process_sell_tx(message: Message, state: FSMContext):
    data = await state.get_data()
    amount = data.get("sell_amount")
    stars = data.get("stars")
    user = message.from_user
    tx = message.text or "—"

    await state.clear()
    await message.answer("✅ Заявка принята. Админ проверит и начислит звёзды.")

    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"🔻 <b>Заявка на продажу</b>\n"
                f"От: {user.full_name} (<code>{user.id}</code>)\n"
                f"{amount} Gram → ≈ {stars} ⭐\n\n"
                f"<code>{tx}</code>"
            )
        except:
            pass


@router.callback_query(F.data == "admin_panel")
async def admin_panel(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(
        f"<b>🛠 Админ-панель</b>\n\n"
        f"Курс: <b>{get_stars_per_gram()} ⭐</b> за 1 Gram",
        reply_markup=admin_menu()
    )
    await callback.answer()


@router.callback_query(F.data == "admin_rate")
async def admin_rate(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_new_rate)
    await callback.message.edit_text(
        f"Текущий курс: <b>{get_stars_per_gram()}</b>\n\n"
        "Введите новый курс (сколько звёзд за 1 Gram):\n"
        "Пример: <code>16.2</code>"
    )
    await callback.answer()


@router.message(AdminStates.waiting_new_rate)
async def set_new_rate(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        new_rate = Decimal(message.text.replace(",", ".").strip())
        if new_rate <= 0:
            raise ValueError
    except:
        await message.answer("Неверное число. Попробуйте ещё раз:")
        return

    config["stars_per_gram"] = str(new_rate)
    save_config(config)
    await state.clear()
    await message.answer(
        f"✅ Курс обновлён: <b>1 Gram = {new_rate} ⭐</b>",
        reply_markup=admin_menu()
    )


@router.callback_query(F.data == "admin_min_sell")
async def admin_min_sell(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_min_sell)
    await callback.message.edit_text(
        f"Текущий минимум: <b>{get_min_sell()}</b> Gram\n\n"
        "Введите новое значение:"
    )
    await callback.answer()


@router.message(AdminStates.waiting_min_sell)
async def set_min_sell(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        value = Decimal(message.text.replace(",", ".").strip())
        if value <= 0:
            raise ValueError
    except:
        await message.answer("Неверное число:")
        return

    config["min_sell_gram"] = str(value)
    save_config(config)
    await state.clear()
    await message.answer(f"✅ Минимум продажи: <b>{value} Gram</b>", reply_markup=admin_menu())


@router.callback_query(F.data == "admin_packages")
async def admin_packages(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(
        "<b>📦 Пакеты покупки</b>\nНажмите на пакет, чтобы удалить:",
        reply_markup=packages_admin_kb()
    )
    await callback.answer()


@router.callback_query(F.data.startswith("delpack_"))
async def delete_package(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    key = callback.data.replace("delpack_", "")
    if key in config["buy_packages"]:
        del config["buy_packages"][key]
        save_config(config)
        await callback.answer("Пакет удалён")
    await callback.message.edit_text(
        "<b>📦 Пакеты покупки</b>",
        reply_markup=packages_admin_kb()
    )


@router.callback_query(F.data == "admin_add_package")
async def add_package_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_package_key)
    await callback.message.edit_text(
        "Введите ключ пакета (латиницей, например <code>buy_25</code>):"
    )
    await callback.answer()


@router.message(AdminStates.waiting_package_key)
async def add_package_key(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    key = message.text.strip().lower()
    if not key.startswith("buy_"):
        key = "buy_" + key
    await state.update_data(new_key=key)
    await state.set_state(AdminStates.waiting_package_gram)
    await message.answer("Сколько Gram в пакете? (например 25):")


@router.message(AdminStates.waiting_package_gram)
async def add_package_gram(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        gram = Decimal(message.text.replace(",", ".").strip())
    except:
        await message.answer("Число:")
        return
    await state.update_data(new_gram=str(gram))
    await state.set_state(AdminStates.waiting_package_stars)
    await message.answer("Сколько звёзд стоит пакет? (целое число):")


@router.message(AdminStates.waiting_package_stars)
async def add_package_stars(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        stars = int(message.text.strip())
    except:
        await message.answer("Целое число:")
        return

    data = await state.get_data()
    key = data["new_key"]
    gram = data["new_gram"]

    config["buy_packages"][key] = {"gram": gram, "stars": stars}
    save_config(config)
    await state.clear()

    await message.answer(
        f"✅ Пакет добавлен:\n<code>{key}</code> → {gram} Gram за {stars} ⭐",
        reply_markup=admin_menu()
    )


@router.callback_query(F.data == "admin_balance")
async def admin_balance_btn(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    try:
        balance = await bot.get_my_star_balance()
        amount = balance.amount
        nano = getattr(balance, "nanostar_amount", 0)
        await callback.message.answer(
            f"<b>⭐ Баланс бота</b>\n\n"
            f"Звёзды: <b>{amount}</b>\n"
            f"Nanostar: {nano}"
        )
    except Exception as e:
        await callback.message.answer(f"Ошибка: <code>{e}</code>")
    await callback.answer()


@router.callback_query(F.data == "admin_reload")
async def admin_reload(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    global config
    config = load_config()
    await callback.answer("Конфиг перезагружен", show_alert=True)


async def main():
    logger.info("Бот NyxGram Exchange запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
