import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters.command import CommandObject
from aiogram.methods import SendMessage

from bot import SUCCESS, deliver_pending, list_requests, normalize_phone, save_application
from config import load_config
from database import Database


ADMIN = 1001


class ConfigTests(unittest.TestCase):
    @patch("config.load_dotenv")
    def test_owner_id_is_required(self, _dotenv):
        with patch.dict("os.environ", {"BOT_TOKEN": "123:test"}, clear=True):
            with self.assertRaisesRegex(ValueError, "ADMIN_CHAT_ID"):
                load_config()

    def test_phone_formats(self):
        for value in ("8 (900) 123-45-67", "+7 900 123 45 67", "79001234567"):
            self.assertEqual(normalize_phone(value), "+79001234567")
        self.assertIsNone(normalize_phone("12345"))


def application(request_id: str = "TEST-1") -> dict:
    return {
        "request_id": request_id,
        "service": "Установка Windows",
        "name": "Иван O'Коннор",
        "phone": "+79991234567",
        "user_id": 123456789,
        "username": None,
        "telegram_name": "Иван",
        "created_at": "03.11.2026 22:00:00 +0300",
    }


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "data" / "requests.sqlite3"
        self.database = Database(self.path)
        self.database.initialize()

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_request_and_delivery_state_survive_reopen(self) -> None:
        data = application()
        self.database.save(data)
        reopened = Database(self.path)
        reopened.initialize()
        total, rows = reopened.page(1)
        self.assertEqual(total, 1)
        for key, value in data.items():
            self.assertEqual(rows[0][key], value)
        self.assertEqual(reopened.pending()[0]["request_id"], data["request_id"])
        reopened.mark_notified(data["request_id"])
        self.assertEqual(Database(self.path).pending(), [])
        self.assertEqual(Database(self.path).page(1)[1][0]["notified"], 1)

    def test_repeated_save_does_not_duplicate_or_reset_delivery(self) -> None:
        self.database.save(application())
        self.database.mark_notified("TEST-1")
        self.database.save(application())
        self.assertEqual(self.database.page(1)[0], 1)
        self.assertEqual(self.database.pending(), [])

    def test_pages_show_newest_first_without_omitting_requests(self) -> None:
        for number in range(7):
            self.database.save(application(str(number)))
        ids = []
        for page in range(1, 4):
            total, rows = self.database.page(page)
            self.assertEqual(total, 7)
            ids.extend(row["request_id"] for row in rows)
        self.assertEqual(ids, [str(number) for number in reversed(range(7))])
        self.assertEqual(self.database.page(4), (7, []))


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "requests.sqlite3"
        self.database = Database(self.path)
        self.database.initialize()
        self.message = SimpleNamespace(from_user=SimpleNamespace(id=ADMIN), answer=AsyncMock())
        self.state = SimpleNamespace(get_data=AsyncMock(return_value=application()), clear=AsyncMock())
        self.notification_event = asyncio.Event()

    async def asyncTearDown(self) -> None:
        self.directory.cleanup()

    async def test_success_is_sent_only_after_durable_save(self) -> None:
        async def assert_saved(text, **kwargs):
            self.assertEqual(text, SUCCESS)
            self.assertEqual(Database(self.path).page(1)[0], 1)

        self.message.answer.side_effect = assert_saved
        await save_application(self.message, self.state, self.database, self.notification_event)
        self.state.clear.assert_awaited_once()
        self.assertTrue(self.notification_event.is_set())

    async def test_disk_error_does_not_acknowledge_or_clear_form(self) -> None:
        database = Mock()
        database.save.side_effect = sqlite3.OperationalError("disk full")
        await save_application(self.message, self.state, database, self.notification_event)
        self.state.clear.assert_not_awaited()
        self.assertFalse(self.notification_event.is_set())
        self.assertNotEqual(self.message.answer.await_args.args[0], SUCCESS)
        self.assertIn("пока не принята", self.message.answer.await_args.args[0])

    async def test_non_owner_cannot_read_database(self) -> None:
        self.message.from_user.id = 111
        database = Mock()
        await list_requests(self.message, CommandObject(command="requests"), database, ADMIN)
        database.page.assert_not_called()
        self.assertIn("только владелец", self.message.answer.await_args.args[0])

    async def test_owner_can_read_second_page_and_undelivered_status(self) -> None:
        for number in range(4):
            self.database.save(application(str(number)))
        await list_requests(
            self.message, CommandObject(command="requests", args="2"), self.database, ADMIN
        )
        responses = [call.args[0] for call in self.message.answer.await_args_list]
        self.assertIn("Страница 2 из 2", responses[0])
        self.assertIn("Заявка №0", responses[1])
        self.assertIn("ожидает отправки", responses[1])

    async def test_invalid_page_is_rejected(self) -> None:
        for argument in ("0", "-1", "abc", "9999999999999999999999"):
            database = Mock()
            await list_requests(
                self.message, CommandObject(command="requests", args=argument), database, ADMIN
            )
            database.page.assert_not_called()

    async def test_notification_is_retried_after_failure_and_reopen(self) -> None:
        self.database.save(application())
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramForbiddenError(
            method=SendMessage(chat_id=ADMIN, text="test"), message="Forbidden"
        )))
        event = SimpleNamespace(clear=Mock(), wait=AsyncMock(side_effect=asyncio.CancelledError))
        with patch("bot.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await deliver_pending(bot, self.database, ADMIN, event)
        self.assertEqual(len(Database(self.path).pending()), 1)

        bot.send_message = AsyncMock()
        with patch("bot.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await deliver_pending(bot, Database(self.path), ADMIN, event)
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], ADMIN)
        self.assertIn("TEST-1", bot.send_message.await_args.args[1])
        self.assertIn("Новая заявка", bot.send_message.await_args.args[1])
        self.assertEqual(Database(self.path).pending(), [])

    async def test_worker_handles_database_read_error_without_losing_loop(self) -> None:
        database = Mock()
        database.pending.side_effect = sqlite3.OperationalError("database locked")
        event = SimpleNamespace(clear=Mock(), wait=AsyncMock(side_effect=asyncio.CancelledError))
        with self.assertRaises(asyncio.CancelledError):
            await deliver_pending(SimpleNamespace(send_message=AsyncMock()), database, ADMIN, event)

    async def test_new_request_wakes_idle_delivery_worker(self) -> None:
        waiting = asyncio.Event()
        delivered = asyncio.Event()

        class ObservedEvent(asyncio.Event):
            async def wait(self):
                waiting.set()
                return await super().wait()

        event = ObservedEvent()
        sender = SimpleNamespace(send_message=AsyncMock(side_effect=lambda *args: delivered.set()))
        task = asyncio.create_task(deliver_pending(sender, self.database, ADMIN, event))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=2)
            waiting.clear()
            sender.send_message.assert_not_awaited()
            await save_application(self.message, self.state, self.database, event)
            await asyncio.wait_for(delivered.wait(), timeout=2)
            # Дождёмся записи статуса и закрытия SQLite перед удалением временной базы.
            await asyncio.wait_for(waiting.wait(), timeout=2)
            self.assertEqual(self.database.pending(), [])
            sender.send_message.assert_awaited_once()
            self.assertEqual(sender.send_message.await_args.args[0], ADMIN)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    unittest.main()
