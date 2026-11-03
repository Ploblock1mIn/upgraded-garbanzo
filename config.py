import os
from dataclasses import dataclass
from pathlib import Path

from aiogram.utils.token import TokenValidationError, validate_token
from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_chat_id: int


def load_config() -> Config:
    load_dotenv(Path(__file__).with_name(".env"), encoding="utf-8-sig")
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Укажите BOT_TOKEN в файле .env рядом с bot.py.")
    try:
        validate_token(token)
    except TokenValidationError:
        raise ValueError("Некорректный формат BOT_TOKEN. Проверьте токен из @BotFather.") from None

    admin_id = os.getenv("ADMIN_CHAT_ID", "").strip()
    if not admin_id:
        raise ValueError("Укажите Telegram ID владельца в ADMIN_CHAT_ID.")
    try:
        admin_chat_id = int(admin_id)
    except ValueError:
        raise ValueError("ADMIN_CHAT_ID должен быть целым числом.") from None
    if admin_chat_id <= 0:
        raise ValueError("ADMIN_CHAT_ID должен быть положительным ID пользователя.")
    return Config(bot_token=token, admin_chat_id=admin_chat_id)
