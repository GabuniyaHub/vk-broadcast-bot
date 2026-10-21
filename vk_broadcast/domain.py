import hashlib
import json
import re
from urllib.parse import urlsplit

INTERVALS = (5, 10, 15, 30, 60)
DEFAULT_CATEGORIES = ("YouTube", "Instagram", "ВКонтакте", "Другое")
ACTIVE = ("queued", "running")


class UserError(Exception):
    pass


class VKError(Exception):
    def __init__(self, code: int, message="", method=""):
        self.code = code
        self.method = method if method in {"users.get", "account.getAppPermissions", "groups.getById", "utils.resolveScreenName", "photos.getWallUploadServer", "photos.saveWallPhoto", "wall.post"} else ""
        # Keep only a known classification, never VK raw text or request_params.
        message = message.lower()
        self.reason = "unspecified"
        if code == 5:
            if any(part in message for part in ("another ip", "different ip", "ip address", "invalid ip", "ip mismatch")):
                self.reason = "ip_restricted"
            elif "expired" in message:
                self.reason = "expired"
            elif any(part in message for part in ("revoked", "revok", "logged out")):
                self.reason = "revoked"
            elif any(part in message for part in ("invalid access_token", "invalid access token", "incorrect access_token")):
                self.reason = "invalid"
            elif any(part in message for part in ("confirm", "validation", "security check")):
                self.reason = "validation"
        super().__init__(f"VK error {code}")

    @property
    def action(self):
        if self.code == 6:
            return "retry"
        if self.code in (5, 27, 28):
            return "auth"
        if self.code in (9, 14, 17, 18, 361):
            return "pause"
        return "fail"

    @property
    def explanation(self):
        if self.code == 5:
            detail = {
                "ip_restricted": "VK сообщил об ограничении токена по IP. Токен получен в другой сети и не принят с IP сервера. Нужен разрешённый для серверного использования пользовательский токен.",
                "expired": "VK сообщил, что срок действия токена истёк. Получите новый пользовательский токен и подключите через /connect.",
                "revoked": "VK сообщил об отзыве токена / завершении сеанса. Получите новый токен и подключите через /connect.",
                "invalid": "VK сообщил, что access_token некорректен. Скопируйте полное значение без access_token=, кавычек и части &expires_in. Если значение полное, получите новый токен.",
                "validation": "VK требует подтверждения авторизации. Проверьте аккаунт в VK и завершите проверку вручную, затем подключите токен заново.",
            }.get(self.reason, "VK отклонил авторизацию, но не уточнил причину. Код 5 сам по себе не доказывает, что токен отозван: возможны ограничения токена или его сеанса. Проверьте полное значение и способ получения.")
            return f"{detail}\nДиагностика: VK 5 / {self.reason}" + (f" / {self.method}" if self.method else "")
        return {
            6: "VK ограничил частоту запросов. Очередь подождёт.",
            7: "Приложению не разрешён этот метод VK API.",
            9: "VK включил защиту от частых действий. Отправки остановлены.",
            14: "VK запросил CAPTCHA. Откройте VK и разрешите её вручную; отправки остановлены.",
            15: "VK запретил доступ. Проверьте права приложения и настройки сообщества.",
            17: "VK требует проверки аккаунта. Выполните её вручную в VK.",
            18: "VK сообщил об удалении или блокировке аккаунта.",
            27: "Нужен пользовательский токен, не токен сообщества.",
            28: "Нужен пользовательский токен, не сервисный ключ.",
            214: "VK не разрешает публиковать на этой стене.",
        }.get(self.code, f"VK отказал в операции (код {self.code}).")


def group_slug(link: str) -> str:
    try:
        url = urlsplit(link.strip())
        port = url.port
    except ValueError:
        raise UserError("Некорректная ссылка VK.") from None
    if url.scheme != "https" or url.hostname not in {"vk.com", "www.vk.com", "m.vk.com"}:
        raise UserError("Принимаются полные ссылки https://vk.com/имя_группы.")
    if url.username or url.password or port not in (None, 443) or url.query or url.fragment:
        raise UserError("Уберите параметры, фрагмент и данные входа из ссылки VK.")
    slug = url.path.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_]{2,100}", slug) or re.fullmatch(r"(?:id|wall|photo|video|event)\d+.*", slug):
        raise UserError("Нужна ссылка на сообщество, не профиль, запись, фото или событие.")
    return slug


def token_text(text: str) -> str:
    token = text.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{20,4096}", token):
        raise UserError("Пришлите только пользовательский VK access_token, без ссылки, пробелов и кавычек.")
    return token


def interval_value(value) -> int:
    try:
        number = int(value)
    except (ValueError, TypeError):
        raise UserError("Интервал должен быть целым числом от 5 до 60 секунд.") from None
    if not 5 <= number <= 60:
        raise UserError("Интервал должен быть от 5 до 60 секунд.")
    return number


def fingerprint(body: str, photos: list) -> str:
    normalized = " ".join(body.split())
    identifiers = [photo.get("unique_id", photo["file_id"]) for photo in photos]
    return hashlib.sha256(json.dumps([normalized, identifiers], ensure_ascii=False).encode()).hexdigest()


def label(status: str) -> str:
    return {"draft": "ожидает подтверждения", "queued": "в очереди", "running": "выполняется", "paused": "приостановлена", "completed": "обработка завершена", "cancelled": "отменена", "pending": "ожидает", "processing": "отправляется", "sent": "опубликовано", "failed": "ошибка", "duplicate": "повтор пропущен", "manual": "нужно разместить вручную", "manual_done": "размещено вручную со слов пользователя", "uncertain": "результат неизвестен"}.get(status, status)
