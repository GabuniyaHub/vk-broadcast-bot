import unittest
from unittest.mock import AsyncMock, Mock

import httpx

from vk_broadcast.domain import VKError
from vk_broadcast.worker import Worker


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setup_worker(self):
        delivery = {"id": "d", "campaign_id": "c", "group_id": 12, "mode": "auto", "token_encrypted": "encrypted", "attachments": "", "body": "Test", "photos": [], "attempts": 0}
        db = Mock()
        for name in ("claim", "may_send", "finish_delivery", "complete_ready", "retry", "block", "attachments"):
            setattr(db, name, AsyncMock())
        db.claim.return_value = delivery
        db.may_send.return_value = True
        vk = Mock(group=AsyncMock(return_value={"can_post": True}), post=AsyncMock(return_value=77))
        vault = Mock(decrypt=Mock(return_value="fake"))
        return Worker(db, vk, Mock(), vault), db, vk, delivery

    async def test_success_is_recorded_with_actual_post_id(self):
        worker, db, vk, _ = self.setup_worker()
        await worker.step()
        self.assertEqual(db.finish_delivery.call_args.args[1], "sent")
        self.assertEqual(db.finish_delivery.call_args.kwargs["post_id"], 77)
        vk.post.assert_awaited_once()

    async def test_captcha_pauses_and_never_retries_post(self):
        worker, db, vk, _ = self.setup_worker()
        vk.post.side_effect = VKError(14)
        await worker.step()
        db.block.assert_awaited_once()
        db.retry.assert_not_awaited()
        self.assertEqual(db.finish_delivery.call_args.args[1], "pending")

    async def test_network_timeout_after_post_is_uncertain_not_failed(self):
        worker, db, vk, _ = self.setup_worker()
        vk.post.side_effect = httpx.ReadTimeout("test")
        await worker.step()
        self.assertEqual(db.finish_delivery.call_args.args[1], "uncertain")
        db.block.assert_awaited_once()
        db.retry.assert_not_awaited()

    async def test_permissions_fall_back_to_manual_without_publishing(self):
        worker, db, vk, _ = self.setup_worker()
        vk.group.return_value = {"can_post": False}
        await worker.step()
        self.assertEqual(db.finish_delivery.call_args.args[1], "manual")
        vk.post.assert_not_awaited()

    async def test_paused_after_upload_does_not_post(self):
        worker, db, vk, _ = self.setup_worker()
        db.may_send.side_effect = [True, False]
        await worker.step()
        vk.post.assert_not_awaited()

    async def test_rate_limit_waits_and_is_bounded(self):
        worker, db, vk, delivery = self.setup_worker()
        vk.post.side_effect = VKError(6)
        await worker.step()
        db.retry.assert_awaited_once()
        delivery["attempts"] = 2
        await worker.step()
        db.block.assert_awaited_once()

    async def test_auth_error_pauses_account(self):
        worker, db, vk, _ = self.setup_worker()
        vk.post.side_effect = VKError(5)
        await worker.step()
        self.assertTrue(db.block.call_args.kwargs["auth"])
