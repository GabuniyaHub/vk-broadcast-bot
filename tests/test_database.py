import asyncio
import os
import unittest
import uuid

import asyncpg
from cryptography.fernet import Fernet

from vk_broadcast.config import Vault
from vk_broadcast.db import Database, init_connection
from vk_broadcast.domain import UserError


@unittest.skipUnless(os.getenv("TEST_DATABASE_URL"), "Set TEST_DATABASE_URL for isolated real PostgreSQL tests")
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.url = os.environ["TEST_DATABASE_URL"]
        self.schema = "test_vk_" + uuid.uuid4().hex
        self.admin = await asyncpg.connect(self.url)
        await self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        async def initialize(conn):
            await init_connection(conn)
            await conn.execute(f'SET search_path TO "{self.schema}"')
        pool = await asyncpg.create_pool(self.url, min_size=1, max_size=4, init=init_connection, server_settings={"search_path": self.schema})
        self.db = Database(pool)
        await self.db.migrate()
        self.vault = Vault(Fernet.generate_key().decode())
        for user_id, vk_id in ((100, 123), (200, 456)):
            await self.db.user(user_id)
            await self.db.connect_user(user_id, {"id": vk_id, "name": "Test VK", "scopes": 8196}, self.vault.encrypt("fake-test-token"))
        self.category = (await self.db.categories())[0]["id"]
        self.group = {"id": 999, "title": "Test Market", "screen_name": "test_market", "can_post": True}
        await self.db.add_groups(100, self.category, [self.group], "auto")

    async def asyncTearDown(self):
        await self.db.pool.close()
        await self.admin.execute(f'DROP SCHEMA "{self.schema}" CASCADE')
        await self.admin.close()

    async def campaign(self, key="test-preview", user_id=100, body="Test offer"):
        return await self.db.preview(user_id, self.category, body, [], 5, key)

    async def test_migrations_idempotent_and_tokens_encrypted(self):
        await self.db.migrate()
        user = await self.db.user(100)
        self.assertNotIn("fake-test-token", user["token_encrypted"])
        self.assertEqual(self.vault.decrypt(user["token_encrypted"]), "fake-test-token")
        self.assertEqual(len(await self.db.categories()), 4)

    async def test_catalog_does_not_authorize_another_user(self):
        self.assertTrue(await self.db.groups(200, catalog=True))
        self.assertFalse(await self.db.eligible(200, self.category))
        with self.assertRaises(UserError):
            await self.campaign(user_id=200)

    async def test_preview_is_idempotent_and_recipient_list_frozen(self):
        first = await self.campaign()
        self.assertEqual(first, await self.campaign())
        await self.db.add_groups(100, self.category, [{**self.group, "id": 1000}], "auto")
        self.assertEqual(len(await self.db.deliveries(100, first)), 1)
        self.assertIsNone(await self.db.campaign(200, first))
        self.assertEqual(await self.db.deliveries(200, first), [])
        with self.assertRaises(UserError):
            await self.db.start(200, first)

    async def test_concurrent_claim_and_repeated_run_do_not_duplicate(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        await self.db.start(100, campaign)
        results = await asyncio.gather(self.db.claim(), self.db.claim())
        self.assertEqual(sum(row is not None for row in results), 1)

    async def test_account_switch_cancels_old_campaigns(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        await self.db.connect_user(100, {"id": 777, "name": "Other", "scopes": 8196}, self.vault.encrypt("other-token"))
        self.assertEqual((await self.db.campaign(100, campaign))["status"], "cancelled")
        self.assertIsNone(await self.db.claim())

    async def test_recovery_marks_uncertain_and_requires_manual_resume(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        await self.db.claim()
        await self.db.recover()
        self.assertEqual((await self.db.campaign(100, campaign))["status"], "paused")
        self.assertEqual((await self.db.deliveries(100, campaign))[0]["status"], "uncertain")
        self.assertIsNone(await self.db.claim())
        await self.db.start(100, campaign, resume=True)
        self.assertIsNone(await self.db.claim())
        await self.db.complete_ready()
        self.assertEqual((await self.db.campaign(100, campaign))["status"], "completed")

    async def test_duplicate_content_cannot_be_sent_again(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        delivery = await self.db.claim()
        await self.db.finish_delivery(delivery, "sent", post_id=42)
        await self.db.complete_ready()
        another = await self.campaign(key="second-preview")
        await self.db.start(100, another)
        await self.db.pool.execute("UPDATE accounts SET next_send_at=now()")
        self.assertIsNone(await self.db.claim())
        self.assertEqual((await self.db.deliveries(100, another))[0]["status"], "duplicate")

    async def test_different_content_same_group_is_deferred_for_cooldown(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        delivery = await self.db.claim()
        await self.db.finish_delivery(delivery, "sent", post_id=42)
        await self.db.complete_ready()
        another = await self.campaign(key="different", body="Other offer")
        await self.db.start(100, another)
        await self.db.pool.execute("UPDATE accounts SET next_send_at=now()")
        self.assertIsNone(await self.db.claim())
        row = (await self.db.deliveries(100, another))[0]
        wait = await self.db.pool.fetchval("SELECT extract(epoch FROM ($1::timestamptz-now()))", row["not_before"])
        self.assertGreater(wait, 3500)

    async def test_same_vk_account_serialized_across_telegram_users(self):
        await self.db.connect_user(200, {"id": 123, "name": "Shared VK", "scopes": 8196}, self.vault.encrypt("fake-test-token"))
        await self.db.add_groups(200, self.category, [{**self.group, "id": 1000}], "auto")
        first = await self.campaign()
        second = await self.campaign(key="other-user", user_id=200)
        await self.db.start(100, first)
        await self.db.start(200, second)
        results = await asyncio.gather(self.db.claim(), self.db.claim())
        self.assertEqual(sum(result is not None for result in results), 1)

    async def test_disabled_group_does_not_publish_and_manual_rows_finish(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        await self.db.change_group(100, 999, self.category, enabled=False)
        self.assertIsNone(await self.db.claim())
        await self.db.complete_ready()
        self.assertEqual((await self.db.deliveries(100, campaign))[0]["error_code"], "group_disabled")

    async def test_captcha_block_survives_token_replacement(self):
        campaign = await self.campaign()
        await self.db.start(100, campaign)
        delivery = await self.db.claim()
        await self.db.finish_delivery(delivery, "pending", "vk_14")
        await self.db.block(delivery, "VK 14: CAPTCHA")
        await self.db.connect_user(100, {"id": 123, "name": "Test VK", "scopes": 8196}, self.vault.encrypt("new-token"))
        with self.assertRaises(UserError):
            await self.db.start(100, campaign, resume=True)

    async def test_telegram_connection_preview_and_owner_confirmation_flow(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from vk_broadcast.bot import Bot
        telegram = SimpleNamespace(send=AsyncMock(), delete=AsyncMock(), call=AsyncMock(), document=AsyncMock(), photo=AsyncMock())
        vk = SimpleNamespace(identity=AsyncMock(return_value={"id": 123, "name": "Test", "scopes": 8196}))
        bot = Bot(self.db, vk, telegram, self.vault, SimpleNamespace(vk_client_id="", vk_version="5.199"))
        def message(text, uid=100, number=1):
            return {"update_id": number, "message": {"message_id": number, "text": text, "from": {"id": uid}, "chat": {"id": uid, "type": "private"}}}
        def callback(data, uid=100, number=2):
            return {"update_id": number, "callback_query": {"id": "query", "data": data, "from": {"id": uid}, "message": {"chat": {"id": uid, "type": "private"}}}}
        await bot.handle(message("/connect"))
        secret = "a" * 64
        await bot.handle(message(secret, number=2))
        telegram.delete.assert_awaited_with(100, 2)
        self.assertNotIn(secret, str(telegram.send.call_args_list))
        self.assertEqual(self.vault.decrypt((await self.db.user(100))["token_encrypted"]), secret)
        await bot.handle(callback(f"newcat:{self.category}", number=3))
        await bot.handle(message("Approved test advertisement", number=4))
        await bot.handle(callback("interval:10", number=5))
        campaigns = await self.db.campaign_list(100)
        self.assertEqual(len(campaigns), 1)
        campaign = campaigns[0]["id"]
        self.assertEqual(campaigns[0]["status"], "draft")
        self.assertIsNone(await self.db.claim())
        telegram.document.assert_awaited()
        with self.assertRaises(UserError):
            await bot.handle(callback(f"run:{campaign}", uid=200, number=6))
        await bot.handle(callback(f"run:{campaign}", number=7))
        self.assertEqual((await self.db.campaign(100, campaign))["status"], "queued")

    async def test_telegram_group_approval_and_private_chat_gate(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from vk_broadcast.bot import Bot
        tg = SimpleNamespace(send=AsyncMock(), call=AsyncMock())
        vk = SimpleNamespace(group=AsyncMock(return_value={**self.group, "id": 1001}))
        bot = Bot(self.db, vk, tg, self.vault, SimpleNamespace(vk_client_id="", vk_version="5.199"))
        await bot.callback(await self.db.user(100), f"addcat:{self.category}", 10)
        await bot.handle({"update_id": 11, "message": {"message_id": 11, "text": "https://vk.com/test_market", "from": {"id": 100}, "chat": {"id": 100, "type": "private"}}})
        pending = await self.db.user(100)
        self.assertEqual(len(await self.db.eligible(100, self.category)), 1)
        await bot.callback(pending, "approve:manual:" + pending["state_data"]["nonce"], 12)
        self.assertEqual(len(await self.db.eligible(100, self.category)), 2)
        self.assertFalse(await self.db.eligible(200, self.category))
        tg.send.reset_mock()
        await bot.handle({"update_id": 13, "message": {"text": "/start", "from": {"id": 100}, "chat": {"id": -999, "type": "group"}}})
        tg.send.assert_not_awaited()

    async def test_facebook_draft_group_selection_and_report_survive_retries(self):
        from vk_broadcast.facebook_store import FacebookStore

        facebook = FacebookStore(self.db.pool)
        await facebook.add_groups(100, "Барахолки", ["first", "second"])
        await facebook.add_groups(100, "БАРАХОЛКИ", ["first"])
        await facebook.add_groups(200, "Барахолки", ["first"])
        category, = await facebook.categories(100, 0)
        self.assertEqual(category["total"], 2)

        campaign = await facebook.create_draft(100, 50, "Объявление", "photo")
        self.assertEqual(await facebook.create_draft(100, 50, "Повтор", None), campaign)
        first = (await facebook.groups(100, 0))[0]
        await facebook.select(100, campaign, "pick", first["id"])
        await facebook.select(100, campaign, "pick", first["id"])
        self.assertEqual(await facebook.progress(100, campaign), {"pending": 1})
        await facebook.select(100, campaign, "drop", first["id"])
        with self.assertRaises(UserError):
            await facebook.start(100, campaign)
        await facebook.select(100, campaign, "addcat", category["id"])
        await facebook.start(100, campaign)
        await facebook.start(100, campaign)

        await facebook.add_groups(100, "Барахолки", ["after-start"])
        with self.assertRaises(UserError):
            await facebook.select(100, campaign, "addcat", category["id"])

        first = await facebook.target(100, campaign)
        await facebook.mark(100, campaign, first["group_id"], "moderation")
        await facebook.mark(100, campaign, first["group_id"], "moderation")
        second = await facebook.target(100, campaign)
        self.assertNotEqual(first["group_id"], second["group_id"])
        await facebook.mark(100, campaign, second["group_id"], "skipped")
        self.assertIsNone(await facebook.target(100, campaign))
        await facebook.mark(100, campaign, first["group_id"], "published")
        with self.assertRaises(UserError):
            await facebook.mark(100, campaign, first["group_id"], "moderation")
        self.assertEqual(await facebook.progress(100, campaign), {"published": 1, "skipped": 1})

    async def test_facebook_prompt_campaign_and_targets_are_isolated_by_owner(self):
        from vk_broadcast.facebook_store import FacebookStore

        facebook = FacebookStore(self.db.pool)
        await facebook.save_prompt(300, 75, "draft")
        self.assertEqual(await facebook.prompt(300, 75), "draft")
        self.assertIsNone(await facebook.prompt(100, 75))
        await facebook.add_groups(300, "Группы", ["mine"])
        await facebook.add_groups(100, "Группы", ["other"])
        campaign = await facebook.create_draft(300, 50, "Объявление", None)
        other_group, = await facebook.groups(100, 0)
        await facebook.select(300, campaign, "pick", other_group["id"])
        self.assertEqual(await facebook.progress(300, campaign), {})

        group, = await facebook.groups(300, 0)
        await facebook.select(300, campaign, "pick", group["id"])
        await facebook.start(300, campaign)
        with self.assertRaises(UserError):
            await facebook.start(100, campaign)
        with self.assertRaises(UserError):
            await facebook.mark(100, campaign, group["id"], "published")
        self.assertFalse(await facebook.targets(100, campaign, 0))
        self.assertEqual(await facebook.progress(300, campaign), {"pending": 1})
        self.assertIsNone(await self.db.pool.fetchval("SELECT id FROM users WHERE id=300"))

    async def test_facebook_repair_recovers_first_link_and_keeps_named_groups(self):
        from vk_broadcast.facebook_store import FacebookStore

        facebook = FacebookStore(self.db.pool)
        await facebook.add_groups(300, "https://www.facebook.com/groups/first/", ["second", "third"])
        await facebook.add_groups(300, "https://m.facebook.com/groups/fourth", ["fifth"])
        await facebook.add_groups(300, "Моя категория", ["fourth"])
        await facebook.add_groups(400, "https://m.facebook.com/groups/fourth", ["other"])

        await self.db.migrate()
        await self.db.migrate()

        self.assertEqual(
            {row["slug"]: row["name"] for row in await facebook.groups(300, 0)},
            {"first": "Без категории", "second": "Без категории", "third": "Без категории",
             "fourth": "Моя категория", "fifth": "Без категории"},
        )
        self.assertEqual(
            {row["slug"]: row["name"] for row in await facebook.groups(400, 0)},
            {"fourth": "Без категории", "other": "Без категории"},
        )
        self.assertEqual(len(await facebook.categories(300, 0)), 2)
