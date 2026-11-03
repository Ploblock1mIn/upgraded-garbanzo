import asyncio
import logging
import re
import sqlite3
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.filters.command import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from config import load_config
from database import Database


logger = logging.getLogger(__name__)
SERVICES = (
    "Ремонт компьютера",
    "Установка Windows",
    "Чистка компьютера от пыли",
)
CANCEL = "Отменить заявку"
RETRY = "Повторить сохранение"
SUCCESS = "Заявку получили, спасибо! Скоро с вами свяжемся."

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
    if value.startswith("+") or (len(digits) == 11 and digits.startswith("7")):
        return "+" + digits
    return digits


@router.message(CommandStart())
@router.message(Command("старт"))
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(Application.service)
    await message.answer(
        "Здравствуйте! С чем нужна помощь?",
        reply_markup=keyboard(*SERVICES, CANCEL),
    )


@router.message(Command("cancel"))
@router.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Заявку отменили. Начать заново — /start.",
        reply_markup=ReplyKeyboardRemove(),
    )


def format_application(data: dict, *, new: bool = False) -> str:
    title = "Новая заявка" if new else "Заявка"
    telegram = f"@{data['username']}" if data['username'] else "не указан"
    return (
        f"{title} №{data['request_id']}\n\n"
        f"Услуга: {data['service']}\n"
        f"Имя: {data['name']}\n"
        f"Телефон: {data['phone']}\n"
        f"Telegram: {telegram}\n"
        f"Имя в Telegram: {data['telegram_name']}\n"
        f"ID пользователя: {data['user_id']}\n"
        f"Дата: {data['created_at']}"
    )


@router.message(Command("requests"))
async def list_requests(
    message: Message, command: CommandObject, database: Database, admin_chat_id: int
) -> None:
    if message.from_user.id != admin_chat_id:
        await message.answer("Просматривать заявки может только владелец бота.")
        return
    argument = (command.args or "1").strip()
    if not re.fullmatch(r"[0-9]{1,9}", argument) or int(argument) < 1:
        await message.answer("Используйте /requests или /requests 2 для нужной страницы.")
        return
    page = int(argument)
    try:
        total, rows = await asyncio.to_thread(database.page, page)
    except sqlite3.Error as error:
        logger.error("Reading requests failed: %s", type(error).__name__)
        await message.answer("Не удалось открыть базу заявок. Попробуйте позже.")
        return
    if total == 0:
        await message.answer("Сохранённых заявок пока нет.")
        return
    pages = (total + 2) // 3
    if page > pages:
        await message.answer(f"Всего страниц: {pages}. Откройте /requests {pages}.")
        return
    await message.answer(f"Всего заявок: {total}. Страница {page} из {pages}, новые сверху.")
    for row in rows:
        status = "отправлено" if row['notified'] else "ожидает отправки"
        await message.answer(format_application(row) + f"\nУведомление владельцу: {status}")
    navigation = []
    if page > 1:
        navigation.append(f"Предыдущая страница: /requests {page - 1}")
    if page < pages:
        navigation.append(f"Следующая страница: /requests {page + 1}")
    if navigation:
        await message.answer("\n".join(navigation))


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
        "По какому номеру с вами связаться? Введите телефон или нажмите «Поделиться контактом».",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="Поделиться контактом", request_contact=True)],
                [KeyboardButton(text=CANCEL)],
            ],
            resize_keyboard=True,
        ),
    )


async def save_application(
    message: Message, state: FSMContext, database: Database, notification_event: asyncio.Event
) -> None:
    data = await state.get_data()
    try:
        await asyncio.to_thread(database.save, data)
    except sqlite3.Error as error:
        logger.error("Saving application failed: %s", type(error).__name__)
        await message.answer(
            "Не удалось сохранить заявку на компьютере. Заявка пока не принята.\n"
            "Нажмите «Повторить сохранение», чтобы попробовать ещё раз.\n"
            "Введённые данные доступны до перезапуска бота.",
            reply_markup=keyboard(RETRY, CANCEL),
        )
        return

    notification_event.set()
    await state.clear()
    await message.answer(SUCCESS, reply_markup=ReplyKeyboardRemove())


@router.message(Application.phone)
async def enter_phone(
    message: Message, state: FSMContext, database: Database, notification_event: asyncio.Event
) -> None:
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
        request_id=uuid4().hex.upper(),
        user_id=message.from_user.id,
        username=message.from_user.username,
        telegram_name=" ".join(message.from_user.full_name.split()),
        created_at=datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S %z"),
    )
    await state.set_state(Application.ready)
    await save_application(message, state, database, notification_event)


@router.message(Application.ready, F.text == RETRY)
async def retry(
    message: Message, state: FSMContext, database: Database, notification_event: asyncio.Event
) -> None:
    await save_application(message, state, database, notification_event)


@router.message(Application.ready)
async def pending_application(message: Message) -> None:
    await message.answer(
        "Заявка ещё не сохранена. Нажмите «Повторить сохранение» или отмените оформление.",
        reply_markup=keyboard(RETRY, CANCEL),
    )


@router.message(StateFilter(None))
async def idle(message: Message) -> None:
    await message.answer("Чтобы оставить заявку, нажмите /start.", reply_markup=ReplyKeyboardRemove())


async def deliver_pending(
    bot: Bot, database: Database, admin_chat_id: int, notification_event: asyncio.Event
) -> None:
    while True:
        # Сбрасываем событие до чтения, чтобы не пропустить заявку во время отправки.
        notification_event.clear()
        rows = []
        try:
            rows = await asyncio.to_thread(database.pending)
            for row in rows:
                try:
                    notification = format_application(row, new=True)
                    await bot.send_message(admin_chat_id, notification)
                except TelegramAPIError as error:
                    logger.warning("Application delivery failed: %s", type(error).__name__)
                    break
                await asyncio.to_thread(database.mark_notified, row['request_id'])
                await asyncio.sleep(0.1)
        except sqlite3.Error as error:
            logger.error("Notification queue database error: %s", type(error).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                notification_event.wait(), timeout=5 if rows and len(rows) == 20 else 30
            )


async def main() -> None:
    config = load_config()
    database = Database(Path(__file__).resolve().parent / "data" / "requests.sqlite3")
    await asyncio.to_thread(database.initialize)
    dispatcher = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dispatcher.include_router(router)
    async with Bot(token=config.bot_token) as bot:
        commands = [
            BotCommand(command="start", description="Оставить заявку"),
            BotCommand(command="cancel", description="Отменить оформление"),
        ]
        await bot.set_my_commands(commands)
        await bot.set_my_commands(
            commands + [BotCommand(command="requests", description="Посмотреть сохранённые заявки")],
            scope=BotCommandScopeChat(chat_id=config.admin_chat_id),
        )
        await bot.delete_webhook(drop_pending_updates=False)
        logger.info("Bot started. Press Ctrl+C to stop.")
        notification_event = asyncio.Event()
        delivery_task = asyncio.create_task(
            deliver_pending(bot, database, config.admin_chat_id, notification_event)
        )
        try:
            await dispatcher.start_polling(
                bot, admin_chat_id=config.admin_chat_id, database=database,
                notification_event=notification_event, close_bot_session=False
            )
        finally:
            delivery_task.cancel()
            with suppress(asyncio.CancelledError):
                await delivery_task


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
    except (sqlite3.Error, OSError) as error:
        logger.error("Local storage error (%s). Check data directory permissions and disk space.", type(error).__name__)
        raise SystemExit(1) from None
