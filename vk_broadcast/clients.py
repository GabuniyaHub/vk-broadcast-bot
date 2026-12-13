import asyncio
import io
import logging
import time
from urllib.parse import urlsplit

import httpx

from .domain import UserError, VKError, group_slug


class TelegramError(Exception):
    def __init__(self, code, retry_after=0, *, not_modified=False):
        self.code, self.retry_after = code, retry_after
        self.not_modified = not_modified
        super().__init__(f"Telegram API error {code}")


class Telegram:
    def __init__(self, client, token):
        self.client, self.token = client, token

    async def call(self, method, data=None, files=None):
        # Never log this URL: the Telegram API embeds the bot credential in its path.
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        if files:
            response = await self.client.post(url, data=data, files=files)
        else:
            response = await self.client.post(url, json=data or {})
        payload = response.json()
        if not payload.get("ok"):
            raise TelegramError(
                payload.get("error_code", response.status_code),
                payload.get("parameters", {}).get("retry_after", 0),
                not_modified="message is not modified" in (payload.get("description") or "").lower(),
            )
        return payload["result"]

    async def send(self, user_id, text, buttons=None, keyboard=False):
        data = {"chat_id": user_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        elif keyboard:
            data["reply_markup"] = {
                "keyboard": [
                    [{"text": "Личный кабинет"}, {"text": "Новая рассылка"}],
                    [{"text": "Мои группы"}, {"text": "Добавить группы"}],
                    [{"text": "Категории"}, {"text": "Рассылки и отчёты"}],
                    [{"text": "Подключение VK"}, {"text": "Помощь"}],
                    [{"text": "Facebook"}],
                ],
                "resize_keyboard": True,
            }
        return await self.call("sendMessage", data)

    async def document(self, user_id, filename, content, caption=""):
        return await self.call("sendDocument", {"chat_id": str(user_id), "caption": caption}, {"document": (filename, content, "text/csv; charset=utf-8")})

    async def photo(self, user_id, file_id, caption=""):
        return await self.call("sendPhoto", {"chat_id": user_id, "photo": file_id, "caption": caption})

    async def photo_file(self, user_id, path, caption=""):
        return await self.call("sendPhoto", {"chat_id": str(user_id), "caption": caption}, {"photo": (path.name, path.read_bytes(), "image/png")})

    async def delete(self, user_id, message_id):
        try:
            await self.call("deleteMessage", {"chat_id": user_id, "message_id": message_id})
        except (TelegramError, httpx.HTTPError):
            pass

    async def image_bytes(self, file_id):
        result = await self.call("getFile", {"file_id": file_id})
        path = result.get("file_path", "")
        if not path or path.startswith("/") or ".." in path or "?" in path or "#" in path:
            raise UserError("Telegram не предоставил корректный путь изображения.")
        if result.get("file_size", 0) > 10_000_000:
            raise UserError("Изображение больше 10 МБ.")
        async with self.client.stream("GET", f"https://api.telegram.org/file/bot{self.token}/{path}") as response:
            response.raise_for_status()
            output = io.BytesIO()
            async for block in response.aiter_bytes():
                if output.tell() + len(block) > 10_000_000:
                    raise UserError("Изображение больше 10 МБ.")
                output.write(block)
            return output.getvalue()


class VK:
    # No messaging methods are implemented or accepted by the adapter.
    METHODS = {"users.get", "account.getAppPermissions", "groups.getById", "utils.resolveScreenName", "photos.getWallUploadServer", "photos.saveWallPhoto", "wall.post"}

    def __init__(self, client, version="5.199"):
        self.client, self.version = client, version
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def call(self, method, token, **params):
        if method not in self.METHODS:
            raise ValueError("VK method not allowed")
        async with self._lock:
            await asyncio.sleep(max(0, 0.4 - (time.monotonic() - self._last)))
            self._last = time.monotonic()
            response = await self.client.post("https://api.vk.com/method/" + method, data={**params, "access_token": token, "v": self.version})
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            details = payload["error"]
            error = VKError(int(details.get("error_code", 0)), str(details.get("error_msg", "")), method)
            logging.getLogger(__name__).warning("vk_api_rejected method=%s code=%s reason=%s", method, error.code, error.reason)
            raise error
        if "response" not in payload:
            raise UserError("VK вернул ответ неизвестного формата.")
        return payload["response"]

    async def identity(self, token):
        users = await self.call("users.get", token)
        if not isinstance(users, list) or len(users) != 1 or users[0].get("deactivated"):
            raise UserError("Нужен действующий пользовательский токен VK, не ключ сообщества.")
        scopes = await self.call("account.getAppPermissions", token)
        if not isinstance(scopes, int):
            raise UserError("Не удалось проверить права токена VK.")
        user = users[0]
        return {"id": int(user["id"]), "name": (str(user.get("first_name", "")) + " " + str(user.get("last_name", ""))).strip(), "scopes": scopes}

    async def group(self, token, reference, is_id=False):
        if is_id:
            group_id = int(reference)
        else:
            slug = group_slug(reference)
            resolved = await self.call("utils.resolveScreenName", token, screen_name=slug)
            if not isinstance(resolved, dict) or resolved.get("type") != "group":
                raise UserError("Ссылка не ведёт на существующее сообщество VK.")
            group_id = int(resolved["object_id"])
        payload = await self.call("groups.getById", token, group_ids=group_id, fields="can_post,wall,description")
        groups = payload.get("groups", []) if isinstance(payload, dict) else payload
        if not groups or len(groups) != 1:
            raise UserError("VK не вернул сообщество.")
        group = groups[0]
        if group.get("deactivated") or int(group.get("is_closed", 1)) != 0 or group.get("type") == "event":
            raise UserError("Можно добавлять только действующие открытые сообщества, не события.")
        return {"id": int(group["id"]), "title": str(group.get("name", "Сообщество"))[:200], "screen_name": str(group.get("screen_name") or f"club{group_id}")[:100], "can_post": bool(group.get("can_post", False)), "description": str(group.get("description", ""))[:2500]}

    @staticmethod
    def validate_upload_url(address):
        url = urlsplit(address)
        domains = ("vk.com", "vkuserphoto.ru", "userapi.com", "vkuser.net")
        if url.scheme != "https" or url.username or url.password or url.port not in (None, 443) or not url.hostname or not any(url.hostname == host or url.hostname.endswith("." + host) for host in domains):
            raise UserError("VK вернул неизвестный адрес загрузки изображения.")
        return address

    async def upload(self, token, image):
        server = await self.call("photos.getWallUploadServer", token)
        address = self.validate_upload_url(server["upload_url"])
        response = await self.client.post(address, files={"photo": ("image.jpg", image, "image/jpeg")})
        response.raise_for_status()
        result = response.json()
        saved = await self.call("photos.saveWallPhoto", token, server=result["server"], photo=result["photo"], hash=result["hash"])
        if not saved:
            raise UserError("VK не сохранил фотографию.")
        photo = saved[0]
        return f"photo{int(photo['owner_id'])}_{int(photo['id'])}"

    async def post(self, token, group_id, body, attachments, guid):
        result = await self.call("wall.post", token, owner_id=-int(group_id), from_group=0, message=body, attachments=attachments or "", guid=guid)
        if not isinstance(result, dict) or not result.get("post_id"):
            # A response without an ID must never be treated as success or blindly retried.
            raise UserError("VK не вернул ID публикации. Результат нужно проверить вручную.")
        return int(result["post_id"])
