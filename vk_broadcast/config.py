import os
from dataclasses import dataclass

from cryptography.fernet import Fernet
from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    telegram_token: str
    database_url: str
    encryption_key: str
    vk_version: str = "5.199"
    vk_client_id: str = ""
    group_cooldown: int = 3600
    duplicate_window: int = 86400

    @classmethod
    def load(cls):
        load_dotenv()
        values = [os.getenv(name, "") for name in ("TELEGRAM_BOT_TOKEN", "DATABASE_URL", "TOKEN_ENCRYPTION_KEY")]
        if not all(values):
            raise ValueError("Set TELEGRAM_BOT_TOKEN, DATABASE_URL and TOKEN_ENCRYPTION_KEY in .env")
        Fernet(values[2].encode())
        cooldown = max(60, int(os.getenv("GROUP_COOLDOWN_SECONDS", "3600")))
        duplicates = max(cooldown, int(os.getenv("DUPLICATE_WINDOW_SECONDS", "86400")))
        app = os.getenv("VK_CLIENT_ID", "")
        if app and not app.isdigit():
            raise ValueError("VK_CLIENT_ID must be numeric")
        return cls(*values, os.getenv("VK_API_VERSION", "5.199"), app, cooldown, duplicates)


class Vault:
    def __init__(self, key: str):
        self.cipher = Fernet(key.encode())

    def encrypt(self, text: str) -> str:
        return self.cipher.encrypt(text.encode()).decode()

    def decrypt(self, text: str) -> str:
        return self.cipher.decrypt(text.encode()).decode()
