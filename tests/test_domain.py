import unittest

from cryptography.fernet import Fernet, InvalidToken

from vk_broadcast.config import Vault
from vk_broadcast.domain import UserError, VKError, fingerprint, group_slug, interval_value, token_text


class DomainTests(unittest.TestCase):
    def test_canonical_vk_links(self):
        self.assertEqual(group_slug("https://vk.com/public123/"), "public123")
        self.assertEqual(group_slug("https://m.vk.com/market_42"), "market_42")

    def test_fake_and_unsafe_urls_rejected(self):
        for address in ["https://vk.com.evil.test/market", "https://vk.com@evil.test/market", "http://vk.com/market", "https://vk.com:8443/market", "https://vk.com/id123", "https://vk.com/wall123_456", "https://vk.com/market?token=secret", "https://vk.com/../market", "https://vk.cc/abc", "https://127.0.0.1/test", "https://vk.com/market#access_token=x"]:
            with self.subTest(address=address), self.assertRaises(UserError):
                group_slug(address)

    def test_token_is_not_url_or_password(self):
        self.assertEqual(token_text(" vk1.a."+"x"*40+" "), "vk1.a."+"x"*40)
        for value in ["https://vk.com/#access_token=abc", "short", "with spaces "*5]:
            with self.assertRaises(UserError):
                token_text(value)

    def test_intervals(self):
        for value in (5, 10, 30, 60):
            self.assertEqual(interval_value(str(value)), value)
        for value in (0, 4, 61, "abc", None):
            with self.assertRaises(UserError):
                interval_value(value)

    def test_encryption_and_wrong_key(self):
        vault = Vault(Fernet.generate_key().decode())
        token = "vk1.a."+"secret"*10
        encrypted = vault.encrypt(token)
        self.assertNotIn(token, encrypted)
        self.assertEqual(vault.decrypt(encrypted), token)
        with self.assertRaises(InvalidToken):
            Vault(Fernet.generate_key().decode()).decrypt(encrypted)

    def test_fingerprint_uses_photo_identity_not_rotating_file_id(self):
        first = [{"file_id": "a", "unique_id": "stable"}]
        second = [{"file_id": "b", "unique_id": "stable"}]
        self.assertEqual(fingerprint("hello  world", first), fingerprint("hello world", second))
        self.assertNotEqual(fingerprint("hello", []), fingerprint("other", []))

    def test_error_classification_does_not_retry_captcha_or_auth(self):
        self.assertEqual(VKError(14).action, "pause")
        self.assertEqual(VKError(9).action, "pause")
        self.assertEqual(VKError(5).action, "auth")
        self.assertEqual(VKError(6).action, "retry")
        self.assertEqual(VKError(214).action, "fail")

    def test_auth_error_reasons_are_specific_without_guessing(self):
        for message, reason in (("access_token has expired", "expired"), ("access_token revoked", "revoked"), ("invalid access_token", "invalid"), ("User authorization failed", "unspecified")):
            error = VKError(5, message, "users.get")
            self.assertEqual(error.reason, reason)
            self.assertIn(reason, error.explanation)
        self.assertNotIn("Токен недействителен или отозван", VKError(5).explanation)
