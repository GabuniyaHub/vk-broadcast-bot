import asyncio
import logging
import os
import signal
import sys

import httpx

from .bot import Bot, button
from .clients import Telegram, TelegramError, VK
from .config import Settings, Vault
from .db import Database
from .domain import UserError, VKError
from .worker import Worker, notify_loop

log = logging.getLogger("vk_broadcast")


async def poll(db, bot, telegram):
    offset = int(await db.pool.fetchval("SELECT value FROM settings WHERE name='telegram_offset'") or 0)
    while True:
        try:
            updates = await telegram.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]})
        except TelegramError as error:
            if error.code in (401, 409):
                raise RuntimeError("Telegram authentication or duplicate poller") from None
            await asyncio.sleep(max(5, error.retry_after))
            continue
        except httpx.HTTPError:
            log.warning("telegram_poll_network_error")
            await asyncio.sleep(5)
            continue
        for update in updates:
            update_id = int(update["update_id"])
            if await db.pool.fetchval("SELECT 1 FROM processed_updates WHERE id=$1", update_id):
                offset = update_id + 1
                continue
            try:
                await bot.handle(update)
            except (UserError, VKError) as error:
                message = update.get("callback_query", {}).get("message") or update.get("message", {})
                sender = update.get("callback_query", {}).get("from") or message.get("from", {})
                user_id = sender.get("id")
                if user_id and message.get("chat", {}).get("type") == "private" and message["chat"].get("id") == user_id:
                    await telegram.send(user_id, error.explanation if isinstance(error, VKError) else str(error))
            except (ValueError, IndexError, KeyError):
                # Invalid callback data must not become a database query or leak input.
                log.warning("invalid_update_shape id=%s", update_id)
            except (httpx.HTTPError, TelegramError) as error:
                # Retrying the same update is safe: preview has a unique request_key,
                # campaign start is a status transition, and group addition is upserted.
                log.warning("update_transport_error id=%s type=%s", update_id, type(error).__name__)
                await asyncio.sleep(max(5, getattr(error, "retry_after", 0)))
                break
            await db.pool.execute("INSERT INTO processed_updates(id) VALUES($1) ON CONFLICT DO NOTHING", update_id)
            offset = update_id + 1
            await db.pool.execute("INSERT INTO settings(name,value) VALUES('telegram_offset',$1) ON CONFLICT(name) DO UPDATE SET value=EXCLUDED.value", str(offset))
        await db.pool.execute("DELETE FROM processed_updates WHERE created_at<now()-interval '7 days'")


async def run(check=False):
    settings = Settings.load()
    db = await Database.connect(settings.database_url, cooldown=settings.group_cooldown, duplicates=settings.duplicate_window)
    guard = await db.pool.acquire()
    try:
        # A single poller/worker owns this database. Held until process termination.
        if not check and not await guard.fetchval("SELECT pg_try_advisory_lock(8942536865)"):
            raise RuntimeError("Another bot instance is active")
        await db.migrate()
        async with httpx.AsyncClient(timeout=httpx.Timeout(45, connect=15), follow_redirects=False, trust_env=False) as client:
            telegram = Telegram(client, settings.telegram_token)
            identity = await telegram.call("getMe")
            webhook = await telegram.call("getWebhookInfo")
            if webhook.get("url"):
                raise RuntimeError("Existing Telegram webhook: remove explicitly before polling")
            log.info("telegram_ready username=%s", identity["username"])
            if check:
                print("PostgreSQL schema: OK; Telegram: @" + identity["username"] + "; webhook: none")
                return
            await db.recover()
            bot = Bot(db, VK(client, settings.vk_version), telegram, Vault(settings.encryption_key), settings)
            worker = Worker(db, bot.vk, telegram, bot.vault)
            await telegram.call("setMyCommands", {"commands": [{"command": name, "description": description} for name, description in [("start", "Личный кабинет"), ("connect", "Подключить или заменить VK-токен"), ("vk", "Проверка и отключение VK"), ("add", "Добавить группы по ссылкам"), ("groups", "Мои группы"), ("catalog", "Общий каталог"), ("categories", "Категории"), ("category", "Создать категорию"), ("new", "Создать объявление"), ("campaigns", "Очередь и отчёты"), ("cancel", "Выйти из текущего ввода"), ("help", "Инструкция"), ("facebook", "Ручные публикации в Facebook")]]})
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
            tasks = [asyncio.create_task(poll(db, bot, telegram)), asyncio.create_task(worker.run()), asyncio.create_task(notify_loop(db, telegram))]
            stopper = asyncio.create_task(stop.wait())
            done, _ = await asyncio.wait([*tasks, stopper], return_when=asyncio.FIRST_COMPLETED)
            # Cancel only local tasks; an in-flight VK call is not blindly replayed on
            # restart because processing rows are recovered as uncertain.
            for task in [*tasks, stopper]:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, stopper, return_exceptions=True)
            for task in done:
                if task is not stopper and not task.cancelled() and task.exception():
                    raise RuntimeError("Bot task failed: " + type(task.exception()).__name__) from None
    finally:
        await db.pool.release(guard)
        await db.pool.close()


def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx INFO logs contain Telegram's token-bearing request URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        asyncio.run(run(check="check" in sys.argv))
    except (KeyboardInterrupt, SystemExit):
        pass
    except Exception as error:
        log.error("service_stopped type=%s", type(error).__name__)
        sys.exit(1)


if __name__ == "__main__":
    main()
