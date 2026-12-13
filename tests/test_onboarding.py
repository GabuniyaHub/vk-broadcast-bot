import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from vk_broadcast.bot import Bot
from vk_broadcast.clients import Telegram


class OnboardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_guide_sends_three_real_images_in_order_and_explicit_token_action(self):
        tg = SimpleNamespace(send=AsyncMock(), photo_file=AsyncMock())
        bot = Bot(None, None, tg, None, SimpleNamespace(vk_client_id=""))
        await bot.onboarding(100)
        self.assertEqual(tg.photo_file.await_count, 3)
        names = []
        for call in tg.photo_file.await_args_list:
            user_id, path, caption = call.args
            self.assertEqual(user_id, 100)
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
            self.assertLessEqual(len(caption), 1024)
            names.append(path.name)
        self.assertEqual(names, ["vkhost-settings.png", "vkhost-permissions.png", "vkhost-copy-token.png"])
        captions = " ".join(call.args[2] for call in tg.photo_file.await_args_list)
        for term in ("4083558", "Пользователь", "Фотографии", "Стена", "Группы", "Доступ в любое время", "access_token=", "ДО следующего"):
            self.assertIn(term, captions)
        last = tg.send.await_args_list[-1].args
        self.assertEqual(last[2][0][0]["callback_data"], "token")
        self.assertIn({"text": "Facebook", "callback_data": "fb:home"}, last[2][-1])
        self.assertNotIn("официальный кабинет разработчика", str(tg.send.await_args_list))

    async def test_local_guide_image_uploaded_as_multipart_not_server_path(self):
        seen = []
        def transport(request):
            seen.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        path = Path(__file__).parents[1] / "vk_broadcast/assets/vkhost-copy-token.png"
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            await Telegram(client, "test-only").photo_file(100, path, "Шаг 3")
        request = seen[0]
        self.assertTrue(request.url.path.endswith("/sendPhoto"))
        self.assertIn("multipart/form-data", request.headers["content-type"])
        self.assertIn(path.read_bytes(), request.content)
        self.assertNotIn(str(path).encode(), request.content)
