import asyncio
import logging

import httpx

from .clients import TelegramError
from .domain import UserError, VKError

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, db, vk, telegram, vault):
        self.db, self.vk, self.telegram, self.vault = db, vk, telegram, vault

    async def step(self):
        delivery = await self.db.claim()
        if not delivery:
            await self.db.complete_ready()
            return False
        post_started = False
        try:
            if not await self.db.may_send(delivery):
                await self.db.finish_delivery(delivery, "pending", "paused_before_request")
                return True
            if delivery["mode"] == "manual":
                await self.db.finish_delivery(delivery, "manual")
                return True
            token = self.vault.decrypt(delivery["token_encrypted"])
            group = await self.vk.group(token, delivery["group_id"], is_id=True)
            if not group["can_post"]:
                await self.db.finish_delivery(delivery, "manual", "wall_not_available")
                return True
            attachments = delivery["attachments"]
            if attachments is None:
                photos = []
                for photo in delivery["photos"]:
                    image = await self.telegram.image_bytes(photo["file_id"])
                    photos.append(await self.vk.upload(token, image))
                attachments = ",".join(photos)
                await self.db.attachments(delivery["campaign_id"], attachments)
            # Recheck after downloads/uploads: pause, revocation or account change may
            # have occurred while network requests were in flight.
            if not await self.db.may_send(delivery):
                await self.db.finish_delivery(delivery, "pending", "paused_before_post")
                return True
            post_started = True
            post_id = await self.vk.post(token, delivery["group_id"], delivery["body"], attachments, str(delivery["id"]))
            await self.db.finish_delivery(delivery, "sent", post_id=post_id)
        except VKError as error:
            if error.action == "retry" and delivery["attempts"] < 2:
                await self.db.retry(delivery)
            elif error.action in ("auth", "pause", "retry"):
                await self.db.finish_delivery(delivery, "pending", f"vk_{error.code}")
                await self.db.block(delivery, f"VK {error.code}: {error.explanation}", auth=error.action == "auth")
            else:
                await self.db.finish_delivery(delivery, "failed", f"vk_{error.code}")
        except (httpx.HTTPError, TelegramError):
            await self.db.finish_delivery(delivery, "uncertain" if post_started else "pending", "network_unknown" if post_started else "network_before_post")
            await self.db.block(delivery, "Ошибка сети. Проверьте доступность сервисов; результат текущей публикации может быть неизвестен." if post_started else "Ошибка сети до публикации. После восстановления связи можно продолжить.")
        except UserError:
            await self.db.finish_delivery(delivery, "uncertain" if post_started else "failed", "unverified_response" if post_started else "preflight_failed")
            if post_started:
                await self.db.block(delivery, "Ответ VK не содержит подтверждённого результата. Проверьте стену вручную.")
        await self.db.complete_ready()
        return True

    async def run(self):
        while True:
            await self.step()
            await asyncio.sleep(1)


async def notify_loop(db, telegram):
    while True:
        row = await db.pool.fetchrow("SELECT * FROM notifications WHERE status='pending' AND next_attempt<=now() ORDER BY id LIMIT 1")
        if not row:
            await asyncio.sleep(2)
            continue
        buttons = None
        if row["campaign_id"]:
            buttons = [[{"text": "Полный отчёт", "callback_data": f"report:{row['campaign_id']}"}], [{"text": "Помощник размещения", "callback_data": f"manual:{row['campaign_id']}"}]]
        try:
            await telegram.send(row["user_id"], row["body"], buttons)
            await db.pool.execute("UPDATE notifications SET status='sent' WHERE id=$1", row["id"])
        except (TelegramError, httpx.HTTPError) as error:
            dead = isinstance(error, TelegramError) and error.code == 403 or row["attempts"] >= 4
            delay = max(60, getattr(error, "retry_after", 0))
            await db.pool.execute("UPDATE notifications SET attempts=attempts+1,status=$2,next_attempt=now()+($3*interval '1 second') WHERE id=$1", row["id"], "failed" if dead else "pending", delay)
            log.warning("notification_delivery_failed type=%s", type(error).__name__)
        await asyncio.sleep(0.1)
