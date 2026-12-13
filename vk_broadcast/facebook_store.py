from pathlib import Path

from .domain import UserError
from .facebook_links import UNCATEGORIZED, group_slug

PAGE_SIZE = 8


async def category_id(conn, user_id, name):
    return await conn.fetchval(
        """INSERT INTO fb_categories (user_id, name, name_key) VALUES ($1, $2, $3)
        ON CONFLICT (user_id, name_key) DO UPDATE SET name=fb_categories.name
        RETURNING id""",
        user_id, name, name.casefold(),
    )


class FacebookStore:
    def __init__(self, pool):
        self.pool = pool

    async def prompt(self, user_id, message_id):
        return await self.pool.fetchval(
            "SELECT kind FROM fb_prompts WHERE user_id=$1 AND message_id=$2", user_id, message_id
        )

    async def save_prompt(self, user_id, message_id, kind):
        await self.pool.execute(
            "INSERT INTO fb_prompts (user_id, message_id, kind) VALUES ($1, $2, $3)",
            user_id, message_id, kind,
        )

    async def add_groups(self, user_id, category, slugs):
        async with self.pool.acquire() as conn, conn.transaction():
            selected_category = await category_id(conn, user_id, category)
            await conn.execute(
                """INSERT INTO fb_groups (user_id, category_id, slug)
                SELECT $1, $2, slug FROM unnest($3::text[]) AS groups(slug)
                ON CONFLICT (user_id, slug) DO UPDATE SET category_id=EXCLUDED.category_id""",
                user_id, selected_category, slugs,
            )

    async def groups(self, user_id, page):
        return await self.pool.fetch(
            """SELECT g.id, g.slug, c.name FROM fb_groups g JOIN fb_categories c ON c.id=g.category_id
            WHERE g.user_id=$1 ORDER BY c.name_key, g.id LIMIT $2 OFFSET $3""",
            user_id, PAGE_SIZE + 1, page * PAGE_SIZE,
        )

    async def categories(self, user_id, page):
        return await self.pool.fetch(
            """SELECT c.id, c.name, count(*) AS total FROM fb_categories c
            JOIN fb_groups g ON g.user_id=c.user_id AND g.category_id=c.id
            WHERE c.user_id=$1 GROUP BY c.id ORDER BY c.id LIMIT $2 OFFSET $3""",
            user_id, PAGE_SIZE + 1, page * PAGE_SIZE,
        )

    async def create_draft(self, user_id, message_id, body, photo_id):
        return await self.pool.fetchval(
            """INSERT INTO fb_campaigns (user_id, message_id, body, photo_id) VALUES ($1, $2, $3, $4)
            ON CONFLICT (user_id, message_id) DO UPDATE SET body=fb_campaigns.body RETURNING id""",
            user_id, message_id, body, photo_id,
        )

    async def campaign(self, user_id, campaign_id, *, conn=None, lock=False):
        sql = "SELECT * FROM fb_campaigns WHERE user_id=$1 AND id=$2"
        if lock:
            sql += " FOR UPDATE"
        campaign = await (conn or self.pool).fetchrow(sql, user_id, campaign_id)
        if not campaign:
            raise UserError("Объявление Facebook не найдено.")
        return campaign

    async def campaigns(self, user_id, page):
        return await self.pool.fetch(
            """SELECT id, left(body, 52) AS title, started_at FROM fb_campaigns WHERE user_id=$1
            ORDER BY id DESC LIMIT $2 OFFSET $3""",
            user_id, PAGE_SIZE + 1, page * PAGE_SIZE,
        )

    async def select(self, user_id, campaign_id, action, item_id):
        async with self.pool.acquire() as conn, conn.transaction():
            campaign = await self.campaign(user_id, campaign_id, conn=conn, lock=True)
            if campaign["started_at"]:
                raise UserError("Список уже зафиксирован. Откройте объявление в разделе «Объявления».")
            if action == "drop":
                await conn.execute(
                    "DELETE FROM fb_targets WHERE campaign_id=$1 AND group_id=$2",
                    campaign_id, item_id,
                )
                return
            await conn.execute(
                """INSERT INTO fb_targets (campaign_id, group_id, slug)
                SELECT $2, id, slug FROM fb_groups
                WHERE user_id=$1 AND (CASE WHEN $4::boolean THEN category_id ELSE id END)=$3
                ON CONFLICT DO NOTHING""",
                user_id, campaign_id, item_id, action == "addcat",
            )

    async def start(self, user_id, campaign_id):
        async with self.pool.acquire() as conn, conn.transaction():
            campaign = await self.campaign(user_id, campaign_id, conn=conn, lock=True)
            if campaign["started_at"]:
                return
            if not await conn.fetchval("SELECT 1 FROM fb_targets WHERE campaign_id=$1 LIMIT 1", campaign_id):
                raise UserError("Сначала выберите хотя бы одну группу Facebook.")
            await conn.execute("UPDATE fb_campaigns SET started_at=now() WHERE id=$1", campaign_id)

    async def targets(self, user_id, campaign_id, page):
        return await self.pool.fetch(
            """SELECT t.* FROM fb_targets t JOIN fb_campaigns c ON c.id=t.campaign_id
            WHERE c.user_id=$1 AND t.campaign_id=$2 ORDER BY t.group_id LIMIT $3 OFFSET $4""",
            user_id, campaign_id, PAGE_SIZE + 1, page * PAGE_SIZE,
        )

    async def progress(self, user_id, campaign_id):
        rows = await self.pool.fetch(
            """SELECT t.status, count(*) AS total FROM fb_targets t
            JOIN fb_campaigns c ON c.id=t.campaign_id
            WHERE c.user_id=$1 AND t.campaign_id=$2 GROUP BY t.status""",
            user_id, campaign_id,
        )
        return {row["status"]: row["total"] for row in rows}

    async def target(self, user_id, campaign_id, group_id=None):
        target = await self.pool.fetchrow(
            """SELECT t.* FROM fb_targets t JOIN fb_campaigns c ON c.id=t.campaign_id
            WHERE c.user_id=$1 AND c.started_at IS NOT NULL AND t.campaign_id=$2
              AND (($3::bigint IS NULL AND t.status='pending') OR t.group_id=$3)
            ORDER BY t.group_id LIMIT 1""",
            user_id, campaign_id, group_id,
        )
        if target is None and group_id is not None:
            raise UserError("Группа в этом объявлении Facebook не найдена.")
        return target

    async def mark(self, user_id, campaign_id, group_id, status):
        changed = await self.pool.fetchval(
            """UPDATE fb_targets t SET status=$4 FROM fb_campaigns c
            WHERE c.id=t.campaign_id AND c.user_id=$1 AND c.started_at IS NOT NULL
              AND t.campaign_id=$2 AND t.group_id=$3
              AND (t.status=$4 OR t.status='pending' OR (t.status='moderation' AND $4='published'))
            RETURNING t.group_id""",
            user_id, campaign_id, group_id, status,
        )
        if changed is None:
            raise UserError("Группа недоступна или её статус уже изменился. Откройте отчёт заново.")


async def migrate_facebook(conn):
    await conn.execute(Path(__file__).with_name("facebook.sql").read_text())
    # Older batches accidentally treated the first link as the category name.
    legacy = await conn.fetch(
        """SELECT c.id, c.user_id, c.name FROM fb_categories c
        WHERE c.name ~* '^https?://' AND EXISTS (SELECT 1 FROM fb_groups g
            WHERE g.user_id=c.user_id AND g.category_id=c.id) ORDER BY c.id"""
    )
    for row in legacy:
        try:
            slug = group_slug(row["name"])
        except UserError:
            continue
        owner = row["user_id"]
        target = await category_id(conn, owner, UNCATEGORIZED)
        await conn.execute(
            "UPDATE fb_groups SET category_id=$3 WHERE user_id=$1 AND category_id=$2",
            owner, row["id"], target,
        )
        await conn.execute(
            """INSERT INTO fb_groups (user_id, category_id, slug) VALUES ($1, $2, $3)
            ON CONFLICT (user_id, slug) DO NOTHING""",
            owner, target, slug,
        )
