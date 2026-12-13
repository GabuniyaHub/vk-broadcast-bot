import json
import uuid
from pathlib import Path

import asyncpg

from .domain import DEFAULT_CATEGORIES, UserError, fingerprint, interval_value, label
from .facebook_store import migrate_facebook


async def init_connection(conn):
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class Database:
    def __init__(self, pool, cooldown=3600, duplicates=86400):
        self.pool, self.cooldown, self.duplicates = pool, cooldown, duplicates

    @classmethod
    async def connect(cls, url, **kwargs):
        pool = await asyncpg.create_pool(url, min_size=1, max_size=4, init=init_connection, command_timeout=30, server_settings={"application_name": "vk-broadcast-bot"})
        return cls(pool, **kwargs)

    async def migrate(self):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(Path(__file__).with_name("schema.sql").read_text())
            await migrate_facebook(conn)
            for name in DEFAULT_CATEGORIES:
                await conn.execute("INSERT INTO categories(name) VALUES($1) ON CONFLICT DO NOTHING", name)

    async def user(self, user_id):
        await self.pool.execute("INSERT INTO users(id) VALUES($1) ON CONFLICT DO NOTHING", user_id)
        return await self.pool.fetchrow("SELECT * FROM users WHERE id=$1", user_id)

    async def state(self, user_id, state="menu", data=None):
        await self.pool.execute("UPDATE users SET state=$2,state_data=$3,state_at=now() WHERE id=$1", user_id, state, data or {})

    async def connect_user(self, user_id, identity, encrypted):
        async with self.pool.acquire() as conn, conn.transaction():
            user = await conn.fetchrow("SELECT * FROM users WHERE id=$1 FOR UPDATE", user_id)
            changed = user["vk_id"] is not None and user["vk_id"] != identity["id"]
            if changed:
                await conn.execute("UPDATE campaigns SET status='cancelled',pause_reason='account_changed' WHERE user_id=$1 AND status IN ('draft','queued','running','paused')", user_id)
            else:
                await conn.execute("UPDATE campaigns SET status='paused',pause_reason='token_updated' WHERE user_id=$1 AND status IN ('queued','running')", user_id)
            await conn.execute("INSERT INTO accounts(vk_id) VALUES($1) ON CONFLICT DO NOTHING", identity["id"])
            await conn.execute("UPDATE users SET vk_id=$2,vk_name=$3,token_encrypted=$4,scopes=$5,connection_generation=connection_generation+1,status='ready',state='menu',state_data='{}',state_at=now() WHERE id=$1", user_id, identity["id"], identity["name"], encrypted, identity["scopes"])

    async def disconnect(self, user_id):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE campaigns SET status='cancelled',pause_reason='disconnected' WHERE user_id=$1 AND status IN ('draft','queued','running','paused')", user_id)
            await conn.execute("UPDATE users SET token_encrypted=NULL,status='disconnected',scopes=0,state='menu',state_data='{}',connection_generation=connection_generation+1 WHERE id=$1", user_id)

    async def categories(self):
        return await self.pool.fetch("SELECT * FROM categories ORDER BY id")

    async def add_category(self, user_id, name):
        name = " ".join(name.split())
        if not 2 <= len(name) <= 80:
            raise UserError("Название категории: от 2 до 80 символов.")
        return await self.pool.fetchrow("INSERT INTO categories(name,created_by) VALUES($1,$2) ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name RETURNING *", name, user_id)

    async def add_groups(self, user_id, category_id, groups, mode):
        if mode not in ("auto", "manual"):
            raise UserError("Неизвестный режим размещения.")
        async with self.pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM categories WHERE id=$1", category_id):
                raise UserError("Категория не найдена.")
            for group in groups:
                await conn.execute("INSERT INTO groups(id,title,screen_name,can_post) VALUES($1,$2,$3,$4) ON CONFLICT(id) DO UPDATE SET title=EXCLUDED.title,screen_name=EXCLUDED.screen_name,can_post=EXCLUDED.can_post,checked_at=now()", group["id"], group["title"], group["screen_name"], group["can_post"])
                await conn.execute("INSERT INTO user_groups(user_id,group_id,category_id,approved,enabled,mode) VALUES($1,$2,$3,true,true,$4) ON CONFLICT(user_id,group_id,category_id) DO UPDATE SET approved=true,enabled=true,mode=EXCLUDED.mode", user_id, group["id"], category_id, mode)

    async def groups(self, user_id, category=None, page=0, catalog=False):
        if catalog:
            return await self.pool.fetch("SELECT DISTINCT g.*,c.name AS category_name,ug.category_id FROM groups g JOIN user_groups ug ON ug.group_id=g.id JOIN categories c ON c.id=ug.category_id WHERE ug.enabled AND ug.approved AND ($1::bigint IS NULL OR c.id=$1) ORDER BY g.id LIMIT 15 OFFSET $2", category, page * 15)
        return await self.pool.fetch("SELECT g.*,ug.category_id,ug.mode,ug.enabled,ug.min_interval,c.name AS category_name FROM user_groups ug JOIN groups g ON g.id=ug.group_id JOIN categories c ON c.id=ug.category_id WHERE ug.user_id=$1 AND ($2::bigint IS NULL OR ug.category_id=$2) ORDER BY g.id,ug.category_id LIMIT 15 OFFSET $3", user_id, category, page * 15)

    async def eligible(self, user_id, category):
        return await self.pool.fetch("SELECT g.*,ug.mode,ug.min_interval FROM user_groups ug JOIN groups g ON g.id=ug.group_id WHERE ug.user_id=$1 AND ug.category_id=$2 AND ug.enabled AND ug.approved ORDER BY g.id", user_id, category)

    async def change_group(self, user_id, group_id, category_id, enabled=None, minimum=None):
        if minimum is not None and not 5 <= minimum <= 86400:
            raise UserError("Минимальный интервал группы: от 5 до 86400 секунд.")
        result = await self.pool.execute("UPDATE user_groups SET enabled=COALESCE($4,enabled),min_interval=COALESCE($5,min_interval) WHERE user_id=$1 AND group_id=$2 AND category_id=$3", user_id, group_id, category_id, enabled, minimum)
        if result.endswith("0"):
            raise UserError("Группа не найдена в вашей базе.")

    async def preview(self, user_id, category, body, photos, interval, request_key):
        interval = interval_value(interval)
        if not body.strip() or len(body) > 4000 or len(photos) > 10:
            raise UserError("Нужен текст до 4000 символов и не более 10 фотографий.")
        user = await self.user(user_id)
        if user["status"] != "ready" or not user["token_encrypted"]:
            raise UserError("Сначала подключите VK.")
        groups = await self.eligible(user_id, category)
        if not groups:
            raise UserError("В категории нет ваших подтверждённых включённых групп.")
        if any(group["mode"] == "auto" for group in groups) and not (user["scopes"] & 8192):
            raise UserError("У VK-токена нет права wall. Замените токен или используйте помощник размещения.")
        if photos and any(group["mode"] == "auto" for group in groups) and not (user["scopes"] & 4):
            raise UserError("У токена нет права photos. Для автоматических публикаций с фото подключите подходящий токен.")
        async with self.pool.acquire() as conn, conn.transaction():
            existing = await conn.fetchval("SELECT id FROM campaigns WHERE request_key=$1 AND user_id=$2", request_key, user_id)
            if existing:
                return existing
            campaign_id = uuid.uuid4()
            await conn.execute("INSERT INTO campaigns(id,user_id,vk_id,generation,request_key,category_id,body,photos,content_hash,interval_seconds) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)", campaign_id, user_id, user["vk_id"], user["connection_generation"], request_key, category, body, photos, fingerprint(body, photos), interval)
            await conn.executemany("INSERT INTO deliveries(id,campaign_id,group_id,title,screen_name,mode,min_interval) VALUES($1,$2,$3,$4,$5,$6,$7)", [(uuid.uuid4(), campaign_id, group["id"], group["title"], group["screen_name"], group["mode"], group["min_interval"]) for group in groups])
            return campaign_id

    async def campaign(self, user_id, campaign_id):
        return await self.pool.fetchrow("SELECT c.*,cat.name AS category_name FROM campaigns c JOIN categories cat ON cat.id=c.category_id WHERE c.id=$1 AND c.user_id=$2", campaign_id, user_id)

    async def campaign_list(self, user_id, page=0):
        return await self.pool.fetch("SELECT c.*,cat.name AS category_name FROM campaigns c JOIN categories cat ON cat.id=c.category_id WHERE user_id=$1 ORDER BY c.created_at DESC LIMIT 10 OFFSET $2", user_id, page*10)

    async def deliveries(self, user_id, campaign_id):
        return await self.pool.fetch("SELECT d.* FROM deliveries d JOIN campaigns c ON c.id=d.campaign_id WHERE c.user_id=$1 AND c.id=$2 ORDER BY d.group_id", user_id, campaign_id)

    async def start(self, user_id, campaign_id, resume=False):
        async with self.pool.acquire() as conn, conn.transaction():
            campaign = await conn.fetchrow("SELECT * FROM campaigns WHERE id=$1 AND user_id=$2 FOR UPDATE", campaign_id, user_id)
            if not campaign:
                raise UserError("Рассылка не найдена.")
            if campaign["status"] in ("queued", "running"):
                return
            if campaign["status"] != ("paused" if resume else "draft"):
                raise UserError("Эту рассылку уже нельзя запустить данной кнопкой.")
            user = await conn.fetchrow("SELECT * FROM users WHERE id=$1 FOR UPDATE", user_id)
            if user["status"] != "ready" or user["vk_id"] != campaign["vk_id"] or not user["token_encrypted"]:
                raise UserError("Подключите тот же аккаунт VK. После смены аккаунта создайте новую рассылку.")
            account = await conn.fetchrow("SELECT * FROM accounts WHERE vk_id=$1", user["vk_id"])
            if account["blocked_reason"]:
                raise UserError("Отправки аккаунта остановлены. Откройте «Подключение VK» и подтвердите устранение причины остановки.")
            if await conn.fetchval("SELECT 1 FROM campaigns WHERE user_id=$1 AND status IN ('queued','running') AND id<>$2", user_id, campaign_id):
                raise UserError("У вас уже выполняется другая рассылка. Сначала завершите или остановите её.")
            await conn.execute("UPDATE campaigns SET status='queued',pause_reason=NULL,generation=$3 WHERE id=$1 AND user_id=$2", campaign_id, user_id, user["connection_generation"])

    async def pause(self, user_id, campaign_id=None, cancel=False):
        return await self.pool.execute("UPDATE campaigns SET status=$3,pause_reason='user' WHERE user_id=$1 AND ($2::uuid IS NULL OR id=$2) AND status IN ('queued','running','paused','draft')", user_id, campaign_id, "cancelled" if cancel else "paused")

    async def unblock(self, user_id):
        user = await self.user(user_id)
        if user["status"] != "ready":
            raise UserError("Сначала подключите исправный токен.")
        await self.pool.execute("UPDATE accounts SET blocked_reason=NULL,next_send_at=GREATEST(next_send_at,now()+interval '60 seconds') WHERE vk_id=$1", user["vk_id"])

    async def claim(self):
        async with self.pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("""SELECT d.*,c.user_id,c.vk_id,c.generation,c.category_id,c.body,c.photos,c.attachments,c.content_hash,c.interval_seconds,u.token_encrypted,u.scopes,u.connection_generation,u.status AS user_status
              FROM deliveries d JOIN campaigns c ON c.id=d.campaign_id JOIN users u ON u.id=c.user_id JOIN accounts a ON a.vk_id=c.vk_id
              WHERE d.status='pending' AND d.not_before<=now() AND c.status IN ('queued','running') AND u.status='ready'
              AND a.blocked_reason IS NULL AND a.next_send_at<=now()
              ORDER BY d.not_before,c.created_at,d.group_id LIMIT 1 FOR UPDATE OF d,c,a SKIP LOCKED""")
            if not row:
                return None
            if row["generation"] != row["connection_generation"]:
                await conn.execute("UPDATE campaigns SET status='paused',pause_reason='connection_changed' WHERE id=$1", row["campaign_id"])
                return None
            enabled = await conn.fetchval("SELECT 1 FROM user_groups WHERE user_id=$1 AND group_id=$2 AND category_id=$3 AND enabled AND approved", row["user_id"], row["group_id"], row["category_id"])
            if not enabled:
                await conn.execute("UPDATE deliveries SET status='failed',error_code='group_disabled' WHERE id=$1", row["id"])
                return None
            duplicate = await conn.fetchval("SELECT 1 FROM post_history WHERE vk_id=$1 AND group_id=$2 AND content_hash=$3 AND posted_at>now()-($4*interval '1 second')", row["vk_id"], row["group_id"], row["content_hash"], self.duplicates)
            if duplicate:
                await conn.execute("UPDATE deliveries SET status='duplicate' WHERE id=$1", row["id"])
                return None
            latest = await conn.fetchval("SELECT max(posted_at) FROM post_history WHERE vk_id=$1 AND group_id=$2", row["vk_id"], row["group_id"])
            if latest:
                wait_until = await conn.fetchval("SELECT $1::timestamptz + ($2*interval '1 second')", latest, max(self.cooldown, row["min_interval"]))
                if await conn.fetchval("SELECT $1::timestamptz>now()", wait_until):
                    await conn.execute("UPDATE deliveries SET not_before=$2 WHERE id=$1", row["id"], wait_until)
                    return None
            await conn.execute("UPDATE campaigns SET status='running' WHERE id=$1", row["campaign_id"])
            await conn.execute("UPDATE deliveries SET status='processing',attempts=attempts+1,updated_at=now() WHERE id=$1", row["id"])
            await conn.execute("UPDATE accounts SET next_send_at=now()+($2*interval '1 second') WHERE vk_id=$1", row["vk_id"], max(row["interval_seconds"], row["min_interval"]))
            return dict(row)

    async def may_send(self, delivery):
        return bool(await self.pool.fetchval("SELECT 1 FROM campaigns c JOIN users u ON u.id=c.user_id JOIN accounts a ON a.vk_id=c.vk_id JOIN user_groups ug ON ug.user_id=c.user_id AND ug.group_id=$2 AND ug.category_id=c.category_id WHERE c.id=$1 AND c.status='running' AND u.status='ready' AND u.connection_generation=c.generation AND a.blocked_reason IS NULL AND ug.enabled AND ug.approved", delivery["campaign_id"], delivery["group_id"]))

    async def attachments(self, campaign_id, value):
        await self.pool.execute("UPDATE campaigns SET attachments=$2 WHERE id=$1", campaign_id, value)

    async def finish_delivery(self, delivery, status, code=None, post_id=None):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE deliveries SET status=$2,error_code=$3,post_id=$4,updated_at=now() WHERE id=$1", delivery["id"], status, code, post_id)
            if status == "sent":
                await conn.execute("INSERT INTO post_history(delivery_id,vk_id,group_id,content_hash) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING", delivery["id"], delivery["vk_id"], delivery["group_id"], delivery["content_hash"])
            await conn.execute("UPDATE accounts SET next_send_at=GREATEST(next_send_at,now()+($2*interval '1 second')) WHERE vk_id=$1", delivery["vk_id"], max(delivery["interval_seconds"], delivery["min_interval"]))

    async def retry(self, delivery):
        await self.pool.execute("UPDATE deliveries SET status='pending',not_before=now()+interval '60 seconds',error_code='vk_6' WHERE id=$1", delivery["id"])
        await self.pool.execute("UPDATE accounts SET next_send_at=GREATEST(next_send_at,now()+interval '60 seconds') WHERE vk_id=$1", delivery["vk_id"])

    async def block(self, delivery, reason, auth=False):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE accounts SET blocked_reason=$2 WHERE vk_id=$1", delivery["vk_id"], reason)
            await conn.execute("UPDATE campaigns SET status='paused',pause_reason=$2 WHERE vk_id=$1 AND status IN ('queued','running')", delivery["vk_id"], reason)
            if auth:
                await conn.execute("UPDATE users SET status='invalid' WHERE vk_id=$1", delivery["vk_id"])
            await conn.execute("INSERT INTO notifications(user_id,event_key,body,campaign_id) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING", delivery["user_id"], f"pause:{delivery['campaign_id']}:{reason}", "Рассылка остановлена. " + reason + "\nПроверьте подключение VK. Неопределённые отправки не повторяются автоматически.", delivery["campaign_id"])

    async def recover(self):
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch("UPDATE deliveries SET status='uncertain',error_code='restart_during_send' WHERE status='processing' RETURNING campaign_id")
            for row in rows:
                campaign = await conn.fetchrow("UPDATE campaigns SET status='paused',pause_reason='restart_during_send' WHERE id=$1 RETURNING *", row["campaign_id"])
                await conn.execute("INSERT INTO notifications(user_id,event_key,body,campaign_id) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING", campaign["user_id"], "restart:"+str(campaign["id"]), "При перезапуске обнаружен незавершённый запрос VK. Его результат неизвестен; автоматического повторения не будет. Проверьте отчёт и стены групп перед продолжением.", campaign["id"])

    async def complete_ready(self):
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch("UPDATE campaigns c SET status='completed' WHERE status IN ('queued','running') AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.campaign_id=c.id AND d.status IN ('pending','processing')) RETURNING id,user_id")
            for row in rows:
                counts = await conn.fetch("SELECT status,count(*) AS n FROM deliveries WHERE campaign_id=$1 GROUP BY status", row["id"])
                text = "Обработка рассылки завершена.\n" + "\n".join(f"{label(item['status'])}: {item['n']}" for item in counts)
                await conn.execute("INSERT INTO notifications(user_id,event_key,body,campaign_id) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING", row["user_id"], "complete:"+str(row["id"]), text, row["id"])

    async def manual(self, user_id, campaign_id):
        return await self.pool.fetchrow("SELECT d.*,c.body,c.photos FROM deliveries d JOIN campaigns c ON c.id=d.campaign_id WHERE c.user_id=$1 AND c.id=$2 AND d.status='manual' ORDER BY d.group_id LIMIT 1", user_id, campaign_id)

    async def manual_done(self, user_id, delivery_id):
        return await self.pool.fetchval("UPDATE deliveries d SET status='manual_done',updated_at=now() FROM campaigns c WHERE c.id=d.campaign_id AND c.user_id=$1 AND d.id=$2 AND d.status='manual' RETURNING c.id", user_id, delivery_id)
