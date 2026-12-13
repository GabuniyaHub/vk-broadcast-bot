import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from vk_broadcast.bot import Bot
from vk_broadcast.clients import Telegram, TelegramError
from vk_broadcast.domain import UserError
from vk_broadcast.facebook import Facebook, PROMPTS
from vk_broadcast.facebook_links import group_slug


def message(message_id, **fields):
    return {"message_id": message_id, "chat": {"type": "private", "id": 100},
            "from": {"id": 100}, **fields}


class FacebookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = AsyncMock()
        self.tg = AsyncMock()
        self.db = SimpleNamespace(pool=AsyncMock(), user=AsyncMock())
        self.bot = Bot(self.db, AsyncMock(), self.tg, AsyncMock(), SimpleNamespace())
        self.bot.command = AsyncMock()
        self.bot.callback = AsyncMock()
        self.bot.facebook = Facebook(self.store, self.tg)
        self.store.campaign.return_value = {"id": 7, "body": "Объявление", "started_at": None}
        self.store.progress.return_value = {}

    def test_group_links_are_canonical_and_restricted_to_group_pages(self):
        self.assertEqual(group_slug("https://m.facebook.com/groups/Sale.123/?ref=share"), "sale.123")
        for link in [
            "https://facebook.com.example.org/groups/123",
            "https://www.facebook.com@elsewhere.com/groups/123",
            "https://www.facebook.com:123/groups/123",
            "https://www.facebook.com/groups/123/posts/4/",
            "https://www.facebook.com/groups/create/",
            "https://www.facebook.com/groups/123/../",
            "https://www.facebook.com/groups/12\t3/",
            "https://www.facebook.com/share/g/123/",
        ]:
            with self.subTest(link=link), self.assertRaises(UserError):
                group_slug(link)

    async def test_facebook_command_does_not_read_vk_user(self):
        await self.bot.handle({"message": message(4, text="/facebook"), "update_id": 1})
        self.assertIn("Facebook", self.tg.send.await_args.args[1])
        self.db.user.assert_not_awaited()
        self.bot.command.assert_not_awaited()

    async def test_main_keyboard_exposes_facebook_button(self):
        telegram = Telegram(None, "test")
        telegram.call = AsyncMock()
        await telegram.send(100, "Личный кабинет", keyboard=True)
        method, payload = telegram.call.await_args.args
        self.assertEqual(method, "sendMessage")
        self.assertIn([{"text": "Facebook"}], payload["reply_markup"]["keyboard"])

    async def test_facebook_keyboard_entry_does_not_read_vk_user(self):
        await self.bot.handle({"message": message(4, text="Facebook"), "update_id": 1})
        self.assertIn("Facebook", self.tg.send.await_args.args[1])
        self.db.user.assert_not_awaited()

    async def test_vk_commands_and_callbacks_keep_their_dispatch(self):
        await self.bot.handle({"message": message(4, text="/connect"), "update_id": 1})
        self.bot.command.assert_awaited_once_with(self.db.user.return_value, "/connect", 1)
        await self.bot.handle({"callback_query": {
            "id": "test", "data": "menu", "from": {"id": 100}, "message": message(5),
        }, "update_id": 2})
        self.bot.callback.assert_awaited_once_with(self.db.user.return_value, "menu", 2)
        self.store.prompt.assert_not_awaited()

    async def test_photo_reply_is_owned_by_facebook_and_does_not_touch_vk_state(self):
        self.store.prompt.return_value = "draft"
        self.store.create_draft.return_value = 7
        reply = {"message_id": 5, "from": {"is_bot": True}, "text": PROMPTS["draft"]}
        await self.bot.handle({"message": message(
            6, caption="Текст", photo=[{"file_id": "small"}, {"file_id": "full"}],
            reply_to_message=reply,
        ), "update_id": 2})
        self.store.prompt.assert_awaited_once_with(100, 5)
        self.store.create_draft.assert_awaited_once_with(100, 6, "Текст", "full")
        self.db.user.assert_not_awaited()

    async def test_ordinary_bot_reply_leaves_facebook_untouched(self):
        handled = await self.bot.facebook.route(100, message(
            6, text="Обычный ответ", reply_to_message={
                "message_id": 5, "from": {"is_bot": True}, "text": "Подключите VK.",
            },
        ), None)
        self.assertFalse(handled)
        self.store.prompt.assert_not_awaited()

    async def test_group_batch_is_deduplicated_and_validated_before_save(self):
        await self.bot.facebook.receive(100, message(
            6, text="Барахолки\nhttps://m.facebook.com/groups/buy/\nhttps://www.facebook.com/groups/buy",
        ), "groups")
        self.store.add_groups.assert_awaited_once_with(100, "Барахолки", ["buy"])
        self.store.add_groups.reset_mock()
        with self.assertRaises(UserError):
            await self.bot.facebook.receive(100, message(
                6, text="Барахолки\nhttps://facebook.com/groups/buy\nhttps://example.com/groups/buy",
            ), "groups")
        self.store.add_groups.assert_not_awaited()

    async def test_links_without_category_keep_the_first_link(self):
        await self.bot.facebook.receive(100, message(
            6, text="https://facebook.com/groups/123/\nhttps://m.facebook.com/groups/sales/",
        ), "groups")
        self.store.add_groups.assert_awaited_once_with(100, "Без категории", ["123", "sales"])

    async def test_single_group_link_can_be_added(self):
        await self.bot.facebook.receive(100, message(6, text="https://facebook.com/groups/123/"), "groups")
        self.store.add_groups.assert_awaited_once_with(100, "Без категории", ["123"])

    async def test_invalid_leading_url_cannot_be_saved_as_a_category(self):
        with self.assertRaises(UserError):
            await self.bot.facebook.receive(100, message(
                6, text="https://example.com/groups/123\nhttps://m.facebook.com/groups/sales/",
            ), "groups")
        self.store.add_groups.assert_not_awaited()

    async def test_group_pages_edit_the_same_message_and_render_compact_links(self):
        self.store.groups.return_value = [{"slug": "123", "name": "Продажи & обмен"}]
        await self.bot.handle({"callback_query": {
            "id": "test", "data": "fb:groups:1", "from": {"id": 100}, "message": message(4),
        }, "update_id": 1})
        method, payload = self.tg.call.await_args.args
        self.assertEqual(method, "editMessageText")
        self.assertEqual(payload["message_id"], 4)
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertIn("страница 2", payload["text"])
        self.assertIn("<b>Продажи &amp; обмен</b>", payload["text"])
        self.assertIn('<a href="https://www.facebook.com/groups/123/">Группа ID 123</a>', payload["text"])
        self.assertEqual(len(payload["reply_markup"]["inline_keyboard"]), 2)
        self.db.user.assert_not_awaited()

    async def test_tapping_the_same_page_does_not_duplicate_the_message(self):
        self.store.groups.return_value = []
        self.tg.call.side_effect = TelegramError(400, not_modified=True)
        await self.bot.facebook.groups(100, 0, message_id=4)
        self.tg.call.assert_awaited_once()

    async def test_group_card_has_copy_for_short_text_and_manual_fallback_for_long_text(self):
        self.store.target.return_value = {"group_id": 3, "slug": "sale", "status": "pending"}
        for body in ("Продам", "д" * 257):
            with self.subTest(length=len(body)):
                self.store.campaign.return_value = {"body": body, "photo_id": "photo-id"}
                await self.bot.facebook.show_group(100, 7, 3)
                _, rendered, buttons = self.tg.send.await_args.args
                self.assertEqual(rendered, body)
                self.assertTrue(any("copy_text" in item for item in buttons[0]) == (len(body) <= 256))
                self.assertEqual(buttons[0][-1]["url"], "https://www.facebook.com/groups/sale/")
                self.tg.photo.assert_awaited_with(100, "photo-id")

    async def test_facebook_buttons_in_group_chat_are_ignored(self):
        await self.bot.handle({"message": message(
            4, text="/facebook", chat={"type": "group", "id": -100},
        ), "update_id": 1})
        await self.bot.handle({"callback_query": {
            "id": "test", "data": "fb:home", "from": {"id": 100},
            "message": message(5, chat={"type": "group", "id": -100}),
        }, "update_id": 2})
        self.tg.send.assert_not_awaited()
        self.db.user.assert_not_awaited()
