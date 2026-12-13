import re
from urllib.parse import urlsplit

from .clients import TelegramError
from .domain import UserError
from .facebook_store import PAGE_SIZE

FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "mbasic.facebook.com"}
GROUP_PATH = re.compile(r"/groups/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/?")
GROUP_LIST_PAGES = {
    "browse", "create", "discover", "feed", "joins", "notifications", "search", "your_groups",
}
STATUSES = {
    "pending": "Ожидает публикации",
    "published": "Опубликовано",
    "moderation": "На модерации",
    "skipped": "Пропущено",
}
MARK_ACTIONS = {"pub": "published", "mod": "moderation", "skip": "skipped"}
PROMPTS = {
    "groups": (
        "Facebook · Добавление групп\n\n"
        "Ответьте на это сообщение. Первая строка — название категории. Далее ссылки "
        "на группы, по одной на строку (до 20 за раз). Пример:\n\n"
        "Объявления\nhttps://www.facebook.com/groups/example"
    ),
    "draft": (
        "Facebook · Новое объявление\n\n"
        "Ответьте на это сообщение текстом либо отправьте одно фото с текстом в подписи."
    ),
}


def group_slug(link):
    try:
        if any(char.isspace() for char in link):
            raise ValueError
        parts = urlsplit(link)
        if parts.scheme in {"http", "https"} and parts.netloc.lower() in FACEBOOK_HOSTS:
            match = GROUP_PATH.fullmatch(parts.path)
            if match:
                slug = match[1].lower()
                if not slug.endswith(".") and ".." not in slug and slug not in GROUP_LIST_PAGES:
                    return slug
    except ValueError:
        pass
    raise UserError("Нужна прямая ссылка вида https://www.facebook.com/groups/название-или-ID.")


def group_url(slug):
    return f"https://www.facebook.com/groups/{slug}/"


def button(text, action, *ids):
    callback = ":".join(("fb", action, *map(str, ids)))
    return {"text": text[:64], "callback_data": callback}


def paged(rows, page, action, *ids):
    nav = []
    if page:
        nav.append(button("←", action, *ids, page - 1))
    if len(rows) > PAGE_SIZE:
        nav.append(button("→", action, *ids, page + 1))
    return [nav] if nav else []


class Facebook:
    def __init__(self, store, telegram):
        self.store, self.tg = store, telegram

    async def route(self, user_id, message, callback):
        if callback:
            data = callback.get("data") or ""
            if not data.startswith("fb:"):
                return False
            try:
                await self.tg.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            except TelegramError:
                pass  # The button may be retried after Telegram's acknowledgement deadline.
            await self.callback(user_id, data)
            return True

        command = (message.get("text") or "").split(maxsplit=1)
        if command and command[0].lower() == "/facebook":
            await self.home(user_id)
            return True

        reply = message.get("reply_to_message") or {}
        if (reply.get("from", {}).get("is_bot") and reply.get("message_id")
                and (reply.get("text") or "").startswith("Facebook · ")):
            kind = await self.store.prompt(user_id, reply["message_id"])
            if kind:
                await self.receive(user_id, message, kind)
                return True
        if message.get("text") == "Facebook":
            await self.home(user_id)
            return True
        return False

    async def callback(self, user_id, data):
        action, *args = data.split(":")[1:]
        actions = {
            "home": (0, self.home),
            "groups": (1, self.groups),
            "rules": (0, self.rules),
            "add": (0, self.add_prompt),
            "new": (0, self.draft_prompt),
            "history": (1, self.history),
            "open": (1, self.open_campaign),
            "cats": (2, self.categories),
            "choose": (2, self.choose_groups),
            "selected": (2, self.selected),
            "go": (1, self.start),
            "next": (1, self.next_group),
            "report": (2, self.report),
            "view": (2, self.show_group),
        }
        try:
            values = [int(arg) for arg in args]
        except ValueError:
            raise UserError("Откройте раздел заново командой /facebook.") from None
        if any(value < 0 or value >= 2**59 for value in values):
            raise UserError("Откройте раздел заново командой /facebook.")
        if action in actions and len(values) == actions[action][0]:
            await actions[action][1](user_id, *values)
        elif action in {"addcat", "pick", "drop"} and len(values) == 2:
            await self.store.select(user_id, values[0], action, values[1])
            await self.picker(user_id, values[0])
        elif action in MARK_ACTIONS and len(values) == 2:
            await self.store.mark(user_id, *values, MARK_ACTIONS[action])
            await self.next_group(user_id, values[0])
        else:
            raise UserError("Откройте раздел заново командой /facebook.")

    async def home(self, user_id):
        await self.tg.send(user_id, "Facebook · Помощник публикаций", [
            [button("Мои группы", "groups", 0), button("Добавить группы", "rules")],
            [button("Новое объявление", "new"), button("Объявления", "history", 0)],
        ])

    async def rules(self, user_id):
        await self.tg.send(
            user_id,
            "Откройте правила каждой группы и убедитесь, что там разрешены объявления этой категории.",
            [[button("Правила проверены", "add")], [button("Назад", "home")]],
        )

    async def prompt(self, user_id, kind):
        result = await self.tg.call("sendMessage", {
            "chat_id": user_id, "text": PROMPTS[kind],
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Ответ для раздела Facebook"},
        })
        await self.store.save_prompt(user_id, result["message_id"], kind)

    async def add_prompt(self, user_id):
        await self.prompt(user_id, "groups")

    async def draft_prompt(self, user_id):
        await self.prompt(user_id, "draft")

    async def receive(self, user_id, message, kind):
        text = (message.get("text") or message.get("caption") or "").strip()
        if text.startswith("vk1.") or re.fullmatch(r"[0-9a-fA-F]{64,}", text) or "access_token=" in text:
            await self.tg.delete(user_id, message["message_id"])
            raise UserError("Похоже на токен. Для раздела Facebook токен не требуется.")
        if kind == "groups":
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if not 2 <= len(lines) <= 21:
                raise UserError("Ответьте на запрос названием категории и 1–20 ссылками на группы.")
            category = " ".join(lines[0].split())
            if not 1 <= len(category) <= 60:
                raise UserError("Название категории должно быть от 1 до 60 символов.")
            slugs = list(dict.fromkeys(group_slug(line) for line in lines[1:]))
            await self.store.add_groups(user_id, category, slugs)
            await self.tg.send(user_id, f"Группы сохранены в категории «{category}»: {len(slugs)}.", [
                [button("Мои группы", "groups", 0), button("Новое объявление", "new")],
                [button("Facebook", "home")],
            ])
            return

        photos = message.get("photo") or []
        if not 1 <= len(text) <= 4000 or message.get("media_group_id") or (
            not photos and not message.get("text")
        ):
            raise UserError("Ответьте на запрос текстом до 4000 символов или одним фото с подписью.")
        campaign_id = await self.store.create_draft(
            user_id, message["message_id"], text, photos[-1]["file_id"] if photos else None
        )
        await self.open_campaign(user_id, campaign_id)

    async def groups(self, user_id, page):
        rows = await self.store.groups(user_id, page)
        buttons = [
            [{"text": f"{row['name']} · {row['slug']}"[:64], "url": group_url(row["slug"])}]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "groups")
        buttons += [[button("Добавить группы", "rules"), button("Facebook", "home")]]
        await self.tg.send(user_id, "Мои группы Facebook" if rows else "Здесь пока нет групп.", buttons)

    async def history(self, user_id, page):
        rows = await self.store.campaigns(user_id, page)
        buttons = [
            [button(("" if row["started_at"] else "Черновик · ") + row["title"], "open", row["id"])]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "history")
        buttons += [[button("Новое объявление", "new"), button("Facebook", "home")]]
        await self.tg.send(user_id, "Объявления Facebook" if rows else "Здесь пока нет объявлений.", buttons)

    async def open_campaign(self, user_id, campaign_id):
        campaign = await self.store.campaign(user_id, campaign_id)
        if campaign["started_at"]:
            await self.report(user_id, campaign_id, 0)
        else:
            await self.picker(user_id, campaign_id, title=campaign["body"][:120])

    async def picker(self, user_id, campaign_id, title=None):
        total = (await self.store.progress(user_id, campaign_id)).get("pending", 0)
        text = f"Выбрано групп: {total}. Можно объединить несколько категорий и отдельных групп."
        if title:
            text = f"Черновик · {title}\n\n{text}"
        buttons = [
            [button("По категориям", "cats", campaign_id, 0), button("По одной группе", "choose", campaign_id, 0)],
        ]
        if total:
            buttons.append([button("Проверить список", "selected", campaign_id, 0)])
        buttons += [[button("К объявлениям", "history", 0), button("Добавить группы", "rules")]]
        await self.tg.send(user_id, text, buttons)

    async def categories(self, user_id, campaign_id, page):
        await self.store.campaign(user_id, campaign_id)
        rows = await self.store.categories(user_id, page)
        buttons = [
            [button(f"+ {row['name']} ({row['total']})", "addcat", campaign_id, row["id"])]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "cats", campaign_id)
        buttons += [[button("К выбору групп", "open", campaign_id)]]
        await self.tg.send(user_id, "Выберите категорию целиком." if rows else "Добавьте группы Facebook.", buttons)

    async def choose_groups(self, user_id, campaign_id, page):
        await self.store.campaign(user_id, campaign_id)
        rows = await self.store.groups(user_id, page)
        buttons = [
            [button(f"+ {row['slug']} · {row['name']}", "pick", campaign_id, row["id"])]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "choose", campaign_id)
        buttons += [[button("К выбору групп", "open", campaign_id)]]
        await self.tg.send(user_id, "Выберите группу." if rows else "Добавьте группы Facebook.", buttons)

    async def selected(self, user_id, campaign_id, page):
        campaign = await self.store.campaign(user_id, campaign_id)
        if campaign["started_at"]:
            await self.report(user_id, campaign_id, 0)
            return
        rows = await self.store.targets(user_id, campaign_id, page)
        buttons = [
            [button(f"Убрать {row['slug']}", "drop", campaign_id, row["group_id"])]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "selected", campaign_id)
        if rows:
            buttons.append([button("Начать ручную публикацию", "go", campaign_id)])
        buttons += [[button("К выбору групп", "open", campaign_id)]]
        await self.tg.send(user_id, "Проверьте выбранные группы. Нажмите на группу, чтобы убрать её.", buttons)

    async def start(self, user_id, campaign_id):
        await self.store.start(user_id, campaign_id)
        await self.next_group(user_id, campaign_id)

    async def next_group(self, user_id, campaign_id):
        target = await self.store.target(user_id, campaign_id)
        if target:
            await self.show_group(user_id, campaign_id, target["group_id"])
        else:
            await self.report(user_id, campaign_id, 0)

    async def report(self, user_id, campaign_id, page):
        campaign = await self.store.campaign(user_id, campaign_id)
        if not campaign["started_at"]:
            await self.picker(user_id, campaign_id)
            return
        counts = await self.store.progress(user_id, campaign_id)
        rows = await self.store.targets(user_id, campaign_id, page)
        buttons = [
            [button(f"{row['slug']} · {STATUSES[row['status']]}", "view", campaign_id, row["group_id"])]
            for row in rows[:PAGE_SIZE]
        ]
        buttons += paged(rows, page, "report", campaign_id)
        if counts.get("pending"):
            buttons.append([button("Следующая группа", "next", campaign_id)])
        buttons += [[button("К объявлениям", "history", 0)]]
        totals = "\n".join(f"{label}: {counts.get(status, 0)}" for status, label in STATUSES.items())
        await self.tg.send(user_id, f"Отчёт Facebook · {campaign['body'][:120]}\n\n{totals}", buttons)

    async def show_group(self, user_id, campaign_id, group_id):
        campaign = await self.store.campaign(user_id, campaign_id)
        group = await self.store.target(user_id, campaign_id, group_id)
        status = group["status"]
        text = campaign["body"]
        copy_allowed = len(text.encode("utf-16-le")) // 2 <= 256
        copy_hint = "" if copy_allowed else "\nСкопируйте текст из следующего сообщения вручную."
        photo_hint = "\nФото прикрепите в Facebook вручную." if campaign["photo_id"] else ""
        await self.tg.send(user_id, f"{group['slug']} · {STATUSES[status]}{copy_hint}{photo_hint}")
        if campaign["photo_id"]:
            await self.tg.photo(user_id, campaign["photo_id"])
        buttons = [[{"text": "Открыть группу", "url": group_url(group["slug"])}]]
        if copy_allowed:
            buttons[0].insert(0, {"text": "Скопировать текст", "copy_text": {"text": text}})
        if status in {"pending", "moderation"}:
            buttons.append([button("Опубликовано", "pub", campaign_id, group_id)])
        if status == "pending":
            buttons.append([button("На модерации", "mod", campaign_id, group_id),
                            button("Пропустить", "skip", campaign_id, group_id)])
        buttons.append([button("Отчёт", "report", campaign_id, 0)])
        await self.tg.send(user_id, text, buttons)
