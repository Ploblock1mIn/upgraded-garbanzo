import asyncio
import logging
import re
from datetime import datetime
from uuid import uuid4

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from config import load_config


logger = logging.getLogger(__name__)
SERVICES = (
    "Ремонт компьютера",
    "Установка Windows",
    "Чистка компьютера от пыли",
)
CANCEL = "Отменить заявку"
RETRY = "Повторить отправку"
SUCCESS = "Спасибо! Ваша заявка принята. Мы скоро с вами свяжемся"

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)


class Application(StatesGroup):
    service = State()
    name = State()
    phone = State()
    ready = State()


def keyboard(*labels: str) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label)] for label in labels],
        resize_keyboard=True,
    )


def normalize_phone(value: str) -> str | None:
    value = value.strip()
    if not re.fullmatch(r"\+?[0-9()\s.\-]+", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if not 10 <= len(digits) <= 15:
        return None
    if len(digits) == 11 and digits.startswith("8"):
        return "+7" + digits[1:]
    return ("+" if value.startswith("+") or len(digits) == 11 and digits.startswith("7") else "") + digits


@router.message(CommandStart())
@router.message(Command("старт"))
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Application.service)
    await message.answer(
        "Здравствуйте! Здесь можно оставить заявку на компьютерные услуги.\n"
        "Выберите услугу:",
        reply_markup=keyboard(*SERVICES, CANCEL),
    )


@router.message(Command("cancel"))
@router.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Оформление отменено. Чтобы оставить новую заявку, нажмите /start.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(F.text.startswith("/"))
async def unknown_command(message: Message) -> None:
    await message.answer("Доступные команды: /start — новая заявка, /cancel — отмена.")


@router.message(Application.service)
async def choose_service(message: Message, state: FSMContext) -> None:
    if message.text not in SERVICES:
        await message.answer("Выберите услугу кнопкой ниже.", reply_markup=keyboard(*SERVICES, CANCEL))
        return
    await state.update_data(service=message.text)
    await state.set_state(Application.name)
    await message.answer("Как вас зовут?", reply_markup=keyboard(CANCEL))


@router.message(Application.name)
async def enter_name(message: Message, state: FSMContext) -> None:
    name = " ".join((message.text or "").split())
    if not 2 <= len(name) <= 100 or not any(char.isalpha() for char in name):
        await message.answer("Введите имя текстом: от 2 до 100 символов.")
        return
    await state.update_data(name=name)
    await state.set_state(Application.phone)
    await message.answer(
        "Введите номер телефона (например, +79991234567) или нажмите «Поделиться контактом».\n"
        "После этого заявка будет отправлена.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Поделиться контактом", request_contact=True)],
                [KeyboardButton(text=CANCEL)],
            ],
            resize_keyboard=True,
        ),
    )


async def send_application(message: Message, state: FSMContext, bot: Bot, admin_chat_id: int) -> None:
    data = await state.get_data()
    user = message.from_user
    telegram = f"@{user.username}" if user.username else "не указан"
    notification = (
        f"📩 Новая заявка №{data['request_id']}\n\n"
        f"Услуга: {data['service']}\n"
        f"Имя: {data['name']}\n"
        f"Телефон: {data['phone']}\n"
        f"Telegram: {telegram}\n"
        f"Имя в Telegram: {' '.join(user.full_name.split())}\n"
        f"ID пользователя: {user.id}\n"
        f"Дата: {data['created_at']}"
    )
    try:
        await bot.send_message(admin_chat_id, notification)
    except TelegramAPIError as error:
        # Do not write names, phones, tokens or the full Telegram request to logs.
        logger.warning("Application delivery failed: %s", type(error).__name__)
        await message.answer(
            "Не удалось подтвердить доставку заявки. Данные сохранены до перезапуска бота.\n"
            "Нажмите «Повторить отправку», чтобы попробовать ещё раз.\n"
            "При сбое связи возможен повтор уведомления с тем же номером заявки.",
            reply_markup=keyboard(RETRY, CANCEL),
        )
        return

    # Clear before replying so another phone message cannot send a duplicate application.
    await state.clear()
    await message.answer(SUCCESS, reply_markup=ReplyKeyboardRemove())


@router.message(Application.phone)
async def enter_phone(message: Message, state: FSMContext, bot: Bot, admin_chat_id: int) -> None:
    if message.contact:
        if message.contact.user_id != message.from_user.id:
            await message.answer("Отправьте свой контакт кнопкой ниже или введите свой номер вручную.")
            return
        value = message.contact.phone_number
    else:
        value = message.text or ""
    phone = normalize_phone(value)
    if phone is None:
        await message.answer("Проверьте номер: нужно от 10 до 15 цифр, например +79991234567.")
        return
    await state.update_data(
        phone=phone,
        request_id=uuid4().hex[:12].upper(),
        created_at=datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S %z"),
    )
    await state.set_state(Application.ready)
    await send_application(message, state, bot, admin_chat_id)


@router.message(Application.ready, F.text == RETRY)
async def retry(message: Message, state: FSMContext, bot: Bot, admin_chat_id: int) -> None:
    await send_application(message, state, bot, admin_chat_id)


@router.message(Application.ready)
async def pending_application(message: Message) -> None:
    await message.answer(
        "Заявка ожидает отправки. Нажмите «Повторить отправку» или отмените оформление.",
        reply_markup=keyboard(RETRY, CANCEL),
    )


@router.message(StateFilter(None))
async def idle(message: Message) -> None:
    await message.answer("Чтобы оставить заявку, нажмите /start.", reply_markup=ReplyKeyboardRemove())


async def main() -> None:
    config = load_config()
    dispatcher = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dispatcher.include_router(router)
    async with Bot(token=config.bot_token) as bot:
        await bot.set_my_commands([
            BotCommand(command="start", description="Оставить заявку"),
            BotCommand(command="cancel", description="Отменить оформление"),
        ])
        await bot.delete_webhook(drop_pending_updates=False)
        logger.info("Bot started. Press Ctrl+C to stop.")
        await dispatcher.start_polling(bot, admin_chat_id=config.admin_chat_id)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
    except ValueError as error:
        logger.error("%s", error)
        raise SystemExit(1) from None
    except TelegramAPIError as error:
        logger.error("Telegram startup error (%s). Check token and connection.", type(error).__name__)
        raise SystemExit(1) from None
