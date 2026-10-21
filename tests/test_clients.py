import unittest

import httpx

from vk_broadcast.clients import VK
from vk_broadcast.domain import UserError


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_messaging_method_can_be_called(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
            vk = VK(client)
            for method in ("messages.send", "execute", "wall.createComment"):
                with self.assertRaises(ValueError):
                    await vk.call(method, "fake")

    async def test_group_must_resolve_to_actual_open_community(self):
        def transport(request):
            if request.url.path.endswith("resolveScreenName"):
                return httpx.Response(200, json={"response": {"type": "user", "object_id": 12}})
            raise AssertionError("Unexpected request")
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            with self.assertRaises(UserError):
                await VK(client).group("fake", "https://vk.com/not_a_group")

    async def test_missing_can_post_is_not_assumed_allowed(self):
        def transport(request):
            return httpx.Response(200, json={"response": {"groups": [{"id": 12, "name": "Market", "is_closed": 0, "screen_name": "market", "type": "page"}]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            result = await VK(client).group("fake", 12, is_id=True)
            self.assertFalse(result["can_post"])

    async def test_closed_group_is_rejected(self):
        def transport(request):
            return httpx.Response(200, json={"response": {"groups": [{"id": 12, "is_closed": 1}]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            with self.assertRaises(UserError):
                await VK(client).group("fake", 12, is_id=True)

    async def test_post_uses_personal_wall_api_and_stable_guid(self):
        seen = []
        def transport(request):
            seen.append(request)
            return httpx.Response(200, json={"response": {"post_id": 33}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            result = await VK(client).post("private-token", 123, "Test", "photo1_2", "stable-guid")
        self.assertEqual(result, 33)
        body = seen[0].content.decode()
        self.assertIn("owner_id=-123", body)
        self.assertIn("from_group=0", body)
        self.assertIn("guid=stable-guid", body)
        self.assertNotIn("private-token", str(seen[0].url))

    def test_upload_url_cannot_escape_vk_domains(self):
        self.assertEqual(VK.validate_upload_url("https://pu.vk.com/upload"), "https://pu.vk.com/upload")
        for address in ("http://pu.vk.com/upload", "https://vk.com.evil.test/upload", "https://127.0.0.1/upload", "https://evil.test/upload"):
            with self.assertRaises(UserError):
                VK.validate_upload_url(address)

    async def test_auth_error_classifies_reason_without_leaking_token(self):
        from vk_broadcast.domain import VKError
        secret = "private-test-token"
        def transport(request):
            return httpx.Response(200, json={"error": {"error_code": 5, "error_msg": "User authorization failed: access_token was given to another IP address " + secret, "request_params": [{"key": "access_token", "value": secret}]}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            with self.assertLogs("vk_broadcast.clients", level="WARNING") as logs:
                with self.assertRaises(VKError) as raised:
                    await VK(client).identity(secret)
        self.assertEqual(raised.exception.reason, "ip_restricted")
        self.assertIn("users.get", raised.exception.explanation)
        self.assertNotIn(secret, raised.exception.explanation)
        self.assertNotIn(secret, str(vars(raised.exception)))
        self.assertNotIn(secret, str(logs.output))
