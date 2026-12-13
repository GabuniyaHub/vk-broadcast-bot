import csv
import io
import secrets
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from .domain import UserError, VKError, interval_value, label, token_text
from .facebook import Facebook
from .facebook_store import FacebookStore


def button(text, data=None, url=None):
    return {"text": text[:64], **({"url": url} if url else {"callback_data": data})}


ALIASES = {"Личный кабинет": "/start", "Новая рассылка": "/new", "Мои группы": "/groups", "Добавить группы": "/add", "Категории": "/categories", "Рассылки и отчёты": "/campaigns", "Подключение VK": "/vk", "Помощь": "/help"}


class Bot:
    def __init__(self, db, vk, telegram, vault, settings):
        self.db, self.vk, self.tg, self.vault, self.settings = db, vk, telegram, vault, settings
        self.facebook = Facebook(FacebookStore(db.pool), telegram) if db is not None else None

    async def handle(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = callback.get("from", {}) if callback else message.get("from", {})
        user_id = sender.get("id")
        if not user_id or sender.get("is_bot") or message.get("chat", {}).get("type") != "private" or message["chat"].get("id") != user_id:
            return
        if self.facebook and await self.facebook.route(user_id, message, callback):
            return
        user = await self.db.user(user_id)
        if callback:
            try:
                await self.tg.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            except Exception:
                pass
            await self.callback(user, callback.get("data", ""), update["update_id"])
            return
        text = str(message.get("text") or message.get("caption") or "").strip()
        text = ALIASES.get(text, text)
        if text.startswith("/"):
            await self.command(user, text, update["update_id"])
            return
        if user["state"] in ("token", "confirm_vk") and (datetime.now(timezone.utc) - user["state_at"]).total_seconds() > 600:
            await self.db.state(user_id)
            await self.tg.delete(user_id, message["message_id"])
            raise UserError("Время подключения истекло. Нажмите «Подключение VK» → «Заменить токен».")
        if user["state"] == "token":
            await self.tg.delete(user_id, message["message_id"])
            token = token_text(text)
            identity = await self.vk.identity(token)
            encrypted = self.vault.encrypt(token)
            if user["vk_id"] and user["vk_id"] != identity["id"]:
                nonce = secrets.token_hex(5)
                await self.db.state(user_id, "confirm_vk", {"identity": identity, "encrypted": encrypted, "nonce": nonce})
                await self.tg.send(user_id, f"Сменить аккаунт VK с «{user['vk_name']}» на «{identity['name']}» (id{identity['id']})?\nВсе незавершённые рассылки старого аккаунта будут отменены. Уже начатый запрос может завершиться; проверяйте отчёты.", [[button("Сменить аккаунт", f"connect:{nonce}")], [button("Отмена", "menu")]])
            else:
                await self.db.connect_user(user_id, identity, encrypted)
                await self.home(user_id)
            return
        # Do not accidentally store a pasted credential inside an advertisement.
        import re
        if text.startswith("vk1.") or re.fullmatch(r"[0-9a-fA-F]{64,}", text) or "access_token=" in text:
            await self.tg.delete(user_id, message["message_id"])
            raise UserError("Похоже на токен. Он не добавлен в объявление. Используйте /connect для подключения VK.")
        await self.require_connection(user)
        state, data = user["state"], user["state_data"]
        if state == "category":
            category = await self.db.add_category(user_id, text)
            await self.db.state(user_id)
            await self.tg.send(user_id, f"Категория «{category['name']}» добавлена.", [[button("Добавить группы", f"addcat:{category['id']}")]])
        elif state == "links":
            links = list(dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()))
            if not links:
                raise UserError("Пришлите ссылки VK, по одной на строку.")
            await self.tg.send(user_id, f"Проверяю ссылки: {len(links)}. Группы ещё не включены в отправку.")
            groups, errors = [], []
            for link in links:
                try:
                    group = await self.vk.group(self.vault.decrypt(user["token_encrypted"]), link)
                    if not any(item["id"] == group["id"] for item in groups):
                        groups.append(group)
                except UserError as error:
                    errors.append(str(error))
                except VKError as error:
                    if error.action in ("pause", "auth", "retry"):
                        raise UserError(error.explanation) from None
                    errors.append(error.explanation)
            if not groups:
                raise UserError("Подходящих групп не найдено. " + " ".join(errors[:3]))
            nonce = secrets.token_hex(5)
            await self.db.state(user_id, "approve_groups", {"category": data["category"], "groups": groups, "nonce": nonce})
            for offset in range(0, len(groups), 10):
                await self.tg.send(user_id, "Проверены открытые сообщества:\n" + "\n\n".join(f"{group['title']}\nhttps://vk.com/{group['screen_name']}\nVK разрешает запись на стене этому аккаунту: {'да' if group['can_post'] else 'нет / не подтверждено'}" for group in groups[offset:offset+10]))
            await self.tg.send(user_id, "Открытая группа не означает разрешение на рекламу. Прочитайте правила каждого сообщества и подтвердите, что ваши объявления выбранной категории там разрешены.\n\nАвто: публикуем от вашего имени только при доступном wall.post, иначе передаём в помощник. Помощник: вы размещаете запись / предлагаете новость вручную.\n" + (f"Отклонено ссылок: {len(errors)}." if errors else ""), [[button("Правила проверены → авто", f"approve:auto:{nonce}")], [button("Правила проверены → помощник", f"approve:manual:{nonce}")], [button("Отмена", "menu")]])
        elif state == "compose":
            photos = message.get("photo")
            if photos:
                if len(data.get("photos", [])) >= 10:
                    raise UserError("В одном объявлении доступно до 10 фотографий.")
                photo = photos[-1]
                data.setdefault("photos", []).append({"file_id": photo["file_id"], "unique_id": photo["file_unique_id"]})
                if text:
                    if len(text) > 4000:
                        raise UserError("Текст объявления: до 4000 символов.")
                    data["body"] = text
            elif text:
                if len(text) > 4000:
                    raise UserError("Текст объявления: до 4000 символов.")
                data["body"] = text
            else:
                raise UserError("Пришлите текст или фотографию как фото, не как документ.")
            await self.db.state(user_id, "compose", data)
            await self.tg.send(user_id, f"Черновик сохранён. Текст: {'есть' if data.get('body') else 'ещё нужен'}. Фото: {len(data.get('photos', []))}.\nМожно отправить новый текст для замены или добавить фото. Альбомы обрабатываются по одной фотографии; дождитесь всех подтверждений.", [[button("Выбрать интервал", "intervals")], [button("Отмена", "menu")]])
        elif state == "group_interval":
            try:
                minimum = int(text)
            except ValueError:
                raise UserError("Введите количество секунд целым числом, от 5 до 86400.") from None
            await self.db.change_group(user_id, data["group"], data["category"], minimum=minimum)
            await self.db.state(user_id)
            await self.tg.send(user_id, "Интервал группы сохранён. Он учитывается дополнительно к интервалу рассылки и защите от повторов.")
        else:
            await self.home(user_id)

    async def require_connection(self, user):
        if user["status"] != "ready" or not user["token_encrypted"]:
            raise UserError("Сначала подключите исправный пользовательский токен VK: /connect.")

    async def home(self, user_id):
        user = await self.db.user(user_id)
        if not user["token_encrypted"]:
            await self.onboarding(user_id)
            return
        account = await self.db.pool.fetchrow("SELECT * FROM accounts WHERE vk_id=$1", user["vk_id"])
        text = f"Личный кабинет\nVK: {user['vk_name']} · id{user['vk_id']}\nПодключение: {'проверено' if user['status']=='ready' else 'требует обновления'}\nПрава wall: {'есть' if user['scopes'] & 8192 else 'нет'}, photos: {'есть' if user['scopes'] & 4 else 'нет'}."
        if account and account["blocked_reason"]:
            text += "\nОтправки аккаунта приостановлены: " + account["blocked_reason"]
        await self.tg.send(user_id, text + "\n\nТолько записи на стенах групп. Личные сообщения и сообщения сообществам не отправляются.", keyboard=True)

    async def onboarding(self, user_id):
        await self.tg.send(user_id, "Как подключить VK для автопубликаций\n\nНужен пользовательский access_token. Создавать своё приложение для описанного способа не требуется. Используем VFeed — ID 4083558.\n\nНиже три шага с примерами. VKHost — сторонний сайт: вход и подтверждение разрешений выполняйте только на странице VK, проверяйте адрес и название приложения.", [[button("Открыть VKHost", url="https://vkhost.github.io/")]])
        assets = Path(__file__).with_name("assets")
        steps = [
            ("vkhost-settings.png", "Шаг 1 из 3. Откройте https://vkhost.github.io/ и нажмите «Настройки »» под списком приложений. Используйте настройки, чтобы выбрать только нужные права."),
            ("vkhost-permissions.png", "Шаг 2 из 3. Тип токена: «Пользователь». ID приложения VFeed: 4083558. Нажмите «снять все» и включите: «Фотографии», «Стена», «Группы», «Доступ в любое время». Затем прокрутите окно вниз и нажмите «Получить». На странице VK проверьте приложение VFeed и подтвердите выбранные разрешения. Пароль и коды входа вводите только на странице VK, не в боте."),
            ("vkhost-copy-token.png", "Шаг 3 из 3. После авторизации откройте адресную строку. Скопируйте только значение ПОСЛЕ access_token= ДО следующего символа &. Не копируйте сам access_token=, &expires_in=0 и остальные параметры. На картинке «ВОТ ТУТ БУДЕТ ТОКЕН» — пример, а не настоящий ключ. Ваш токен часто начинается с vk1.a.; копируйте его целиком без пробелов и кавычек."),
        ]
        for filename, caption in steps:
            await self.tg.photo_file(user_id, assets / filename, caption)
        text = ("Подключение токена\n\n1. Нажмите «Ввести / заменить токен» ниже.\n2. Следующим сообщением отправьте только скопированный токен. На ввод — 10 минут.\n3. Дождитесь кабинета с аккаунтом и правами wall/photos. Затем /add — группы, /new — объявление.\n\nСообщение с токеном бот попытается удалить; сохранённый токен шифруется. Не отправляйте пароль VK, код входа или токен сообщества.\n\nЕсли VK пишет «application is blocked» / «Сервис заблокирован», авторизация выбранного приложения недоступна. При ip_restricted токен не принят с IP сервера. Право «Доступ в любое время» не гарантирует устранение ограничений. Пришлите администратору только текст ошибки, без токена. Доступность VFeed и выдача прав могут измениться; вход сам по себе не гарантирует автопубликацию.")
        buttons = [
            [button("Ввести / заменить токен", "token")],
            [button("Открыть VKHost", url="https://vkhost.github.io/")],
            [button("Личный кабинет", "home"), button("Facebook", "fb:home")],
        ]
        if self.settings.vk_client_id:
            address = "https://oauth.vk.com/authorize?" + urlencode({"client_id": self.settings.vk_client_id, "redirect_uri": "https://oauth.vk.com/blank.html", "scope": "wall,photos,groups,offline", "response_type": "token", "display": "page", "v": self.settings.vk_version})
            buttons.insert(0, [button("Авторизация своего приложения VK", url=address)])
        await self.tg.send(user_id, text, buttons)

    async def choose_categories(self, user_id, action, page=0):
        categories = await self.db.categories()
        buttons = [[button(category["name"], f"{action}:{category['id']}")] for category in categories[page*10:(page+1)*10]]
        if len(categories) > (page+1)*10:
            buttons.append([button("Дальше →", f"cats:{action}:{page+1}")])
        if page:
            buttons.append([button("← Назад", f"cats:{action}:{page-1}")])
        await self.tg.send(user_id, "Выберите категорию. YouTube / Instagram / VK — тематика объявления; размещение всегда только во VK.", buttons)

    async def command(self, user, text, update_id):
        user_id = user["id"]
        name, _, argument = text.partition(" ")
        name = name.split("@")[0].lower()
        if name in ("/start", "/cancel", "/menu"):
            await self.db.state(user_id)
            await self.home(user_id)
        elif name in ("/connect", "/token"):
            await self.begin_token(user_id)
        elif name == "/vk":
            await self.profile(user_id)
        elif name == "/help":
            await self.tg.send(user_id, "VK Broadcast\n/start — кабинет\n/connect — добавить или заменить VK-токен\n/vk — проверка, смена аккаунта, отключение\n/categories — категории\n/category Название — создать категорию\n/add — добавить группы по ссылкам\n/groups — мои группы и интервалы\n/catalog — общий каталог; добавление в вашу базу требует подтверждения правил\n/new — объявление с текстом и фото\n/campaigns — очередь, пауза, отмена, отчёт\n/cancel — выйти из ввода (очередь не отменяется)\n\nИнтервал между разными группами: 5–60 секунд. Это не гарантия от блокировки. Повторное объявление блокируется на 24 часа; новая публикация в той же группе по умолчанию не чаще раза в час. Ограничения VK имеют приоритет. При CAPTCHA отправки остановятся.\n\nРучной помощник не отправляет запись в VK сам: открывает нужную группу и выдаёт подготовленный материал. Никому в личные сообщения бот не пишет.")
        else:
            await self.require_connection(user)
            if name in ("/categories", "/add", "/new"):
                await self.choose_categories(user_id, {"/categories": "categoryview", "/add": "addcat", "/new": "newcat"}[name])
            elif name == "/category":
                if argument:
                    category = await self.db.add_category(user_id, argument)
                    await self.tg.send(user_id, f"Категория добавлена: {category['name']}")
                else:
                    await self.db.state(user_id, "category")
                    await self.tg.send(user_id, "Введите название категории (2–80 символов).")
            elif name in ("/groups", "/catalog"):
                await self.show_groups(user_id, catalog=name == "/catalog")
            elif name == "/campaigns":
                await self.show_campaigns(user_id)
            else:
                raise UserError("Неизвестная команда. /help — список действий.")

    async def begin_token(self, user_id):
        await self.db.pause(user_id)
        await self.db.state(user_id, "token")
        await self.tg.send(user_id, "Пришлите только пользовательский VK access_token. На ввод — 10 минут. Ваши активные рассылки поставлены на паузу; уже начатый запрос может завершиться. После подключения продолжение выполняется отдельно.\n\nЕсли не знаете, где взять токен, откройте инструкцию:", [[button("Инструкция VK", "instructions")], [button("Отмена", "menu")]])

    async def profile(self, user_id):
        user = await self.db.user(user_id)
        await self.tg.send(user_id, (f"Подключён VK: {user['vk_name']} · id{user['vk_id']}\nСтатус: {user['status']}\n" if user["vk_id"] else "VK ещё не подключён.\n") + "Токен не отображается. Автообновление чужого произвольного access_token невозможно без соответствующего OAuth-потока. Если он отозван или истёк — подключите новый.", [[button("Проверить подключение", "check")], [button("Заменить токен / сменить VK", "token")], [button("Причина остановки устранена вручную", "unblock_info")], [button("Отключить VK", "disconnect_info")], [button("Инструкция", "instructions")]])

    async def show_groups(self, user_id, page=0, catalog=False, category=None):
        rows = await self.db.groups(user_id, category, page, catalog)
        title = "Общий каталог" if catalog else "Мои группы"
        if not rows:
            await self.tg.send(user_id, title + ": пока пусто.", [[button("Добавить группу", "add")], [button("Создать категорию", "categorynew")]])
            return
        for group in rows:
            text = f"{group['title']}\nhttps://vk.com/{group['screen_name']}\nКатегория: {group['category_name']}"
            if catalog:
                text += "\nЧтобы использовать группу, добавьте её ссылку через «Добавить группы» и подтвердите правила."
                buttons = [[button("Открыть VK", url=f"https://vk.com/{group['screen_name']}")]]
            else:
                text += f"\nРежим: {'авто / помощник при запрете VK' if group['mode']=='auto' else 'помощник'}\nВключена: {'да' if group['enabled'] else 'нет'}; минимальная пауза: {group['min_interval']} с."
                buttons = [[button("Выключить" if group["enabled"] else "Включить", f"enable:{group['id']}:{group['category_id']}:{0 if group['enabled'] else 1}"), button("Интервал", f"minimum:{group['id']}:{group['category_id']}")]]
            await self.tg.send(user_id, text, buttons)
        await self.tg.send(user_id, f"{title}, страница {page+1}", [[button("Следующая страница", f"gpage:{page+1}:{int(catalog)}:{category or 0}")], [button("Добавить группы", "add")]])

    async def show_campaigns(self, user_id, page=0):
        campaigns = await self.db.campaign_list(user_id, page)
        if not campaigns:
            await self.tg.send(user_id, "Рассылок пока нет.", [[button("Создать объявление", "new")]])
            return
        for campaign in campaigns:
            await self.tg.send(user_id, f"{campaign['category_name']} · {campaign['created_at'].strftime('%d.%m %H:%M UTC')}\n{label(campaign['status'])}\nИнтервал: {campaign['interval_seconds']} с.\n{campaign['body'][:250]}", [[button("Отчёт", f"report:{campaign['id']}"), button("Пауза", f"pause:{campaign['id']}")], [button("Продолжить", f"resume_info:{campaign['id']}"), button("Отменить", f"cancel_info:{campaign['id']}")]])
        await self.tg.send(user_id, "История рассылок", [[button("Следующая страница", f"cpage:{page+1}")]])

    async def preview(self, user, update_id):
        if user["state"] != "compose":
            raise UserError("Черновик устарел. Создайте новое объявление: /new.")
        data = user["state_data"]
        campaign_id = await self.db.preview(user["id"], data["category"], data.get("body", ""), data.get("photos", []), data.get("interval", 10), f"preview:{update_id}")
        campaign = await self.db.campaign(user["id"], campaign_id)
        recipients = await self.db.deliveries(user["id"], campaign_id)
        csv_content = self.csv_rows(recipients, preview=True)
        await self.tg.document(user["id"], f"recipients-{campaign_id}.csv", csv_content, "Полный зафиксированный список получателей. Новые группы в эту рассылку автоматически не добавятся.")
        await self.tg.send(user["id"], "Текст объявления:\n\n" + campaign["body"])
        for index, photo in enumerate(campaign["photos"]):
            await self.tg.photo(user["id"], photo["file_id"], f"Изображение {index+1} из {len(campaign['photos'])}")
        await self.tg.send(user["id"], f"Предпросмотр\nКатегория: {campaign['category_name']}\nГрупп: {len(recipients)}\nФото: {len(campaign['photos'])}\nИнтервал: {campaign['interval_seconds']} с. Ограничения группы/VK могут его увеличить.\n\nПроверьте приложенный список и текст. Нажатие «Запустить» разрешает размещение этого объявления в этих группах от подключённого аккаунта. Если VK не позволяет публикацию, группа перейдёт в ручной помощник. Гарантии отсутствия блокировки нет.", [[button(f"Запустить в {len(recipients)} групп", f"run:{campaign_id}")], [button("Изменить черновик", "intervals")], [button("Отменить", f"cancel_info:{campaign_id}")]])

    @staticmethod
    def csv_rows(rows, preview=False):
        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(["group_id", "title", "url", "mode" if preview else "status", "post_url", "error"])
        for row in rows:
            title = row["title"]
            if title.startswith(("=", "+", "-", "@")):
                title = "'" + title
            writer.writerow([row["group_id"], title, f"https://vk.com/{row['screen_name']}", row["mode"] if preview else label(row["status"]), f"https://vk.com/wall-{row['group_id']}_{row['post_id']}" if row["post_id"] else "", row["error_code"] or ""])
        return ("\ufeff" + stream.getvalue()).encode()

    async def report(self, user_id, campaign_id):
        campaign = await self.db.campaign(user_id, campaign_id)
        if not campaign:
            raise UserError("Рассылка не найдена.")
        rows = await self.db.deliveries(user_id, campaign_id)
        counts = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        text = f"Отчёт · {campaign['category_name']}\n{label(campaign['status'])}\n" + "\n".join(f"{label(key)}: {value}" for key, value in counts.items())
        if campaign["pause_reason"]:
            text += "\nПричина паузы: " + campaign["pause_reason"]
        text += "\n\n«Результат неизвестен» не означает ошибку или успех. Проверьте стену вручную: эти запросы не повторяются автоматически. Уже начатый запрос может завершиться после нажатия паузы/отмены."
        await self.tg.send(user_id, text, [[button("Помощник размещения", f"manual:{campaign_id}")], [button("Продолжить", f"resume_info:{campaign_id}")]])
        await self.tg.document(user_id, f"report-{campaign_id}.csv", self.csv_rows(rows), "Все группы, статусы, ошибки и ссылки на подтверждённые публикации.")

    async def manual(self, user_id, campaign_id):
        row = await self.db.manual(user_id, campaign_id)
        if not row:
            await self.tg.send(user_id, "Для этой рассылки нет необработанных заданий помощника.")
            return
        await self.tg.send(user_id, f"Ручное размещение · {row['title']}\nСкопируйте текст ниже, откройте VK и разместите запись / предложите новость по правилам сообщества. Эта операция автоматически в VK не отправляется.")
        await self.tg.send(user_id, row["body"])
        for photo in row["photos"]:
            await self.tg.photo(user_id, photo["file_id"])
        await self.tg.send(user_id, "Подтверждайте только фактически выполненное вами размещение. В отчёте оно будет отмечено как ручное, со слов пользователя.", [[button("Открыть группу VK", url=f"https://vk.com/{row['screen_name']}")], [button("Я разместил / предложил запись", f"done:{row['id']}")]])

    async def callback(self, user, data, update_id):
        user_id = user["id"]
        parts = data.split(":")
        action = parts[0]
        if action in ("menu", "home"):
            await self.db.state(user_id)
            return await self.home(user_id)
        if action == "instructions":
            return await self.onboarding(user_id)
        if action == "token":
            return await self.begin_token(user_id)
        if action == "connect":
            if user["state"] != "confirm_vk" or user["state_data"].get("nonce") != parts[1] or (datetime.now(timezone.utc)-user["state_at"]).total_seconds() > 600:
                raise UserError("Подтверждение подключения устарело. /connect")
            pending = user["state_data"]
            await self.db.connect_user(user_id, pending["identity"], pending["encrypted"])
            return await self.home(user_id)
        if action == "check":
            if not user["token_encrypted"]:
                return await self.onboarding(user_id)
            try:
                identity = await self.vk.identity(self.vault.decrypt(user["token_encrypted"]))
            except VKError as error:
                await self.db.pause(user_id)
                if error.action == "auth":
                    await self.db.pool.execute("UPDATE users SET status='invalid' WHERE id=$1", user_id)
                raise UserError(error.explanation) from None
            if identity["id"] != user["vk_id"]:
                raise UserError("Аккаунт токена отличается. Выполните /connect.")
            await self.db.pool.execute("UPDATE users SET scopes=$2,status='ready' WHERE id=$1", user_id, identity["scopes"])
            await self.tg.send(user_id, "Токен принят. Это не проверка возможности публикации в каждой группе. CAPTCHA/ограничение стены может сохраняться; его нужно устранить в VK вручную.")
            return await self.home(user_id)
        if action == "disconnect_info":
            return await self.tg.send(user_id, "Удалить сохранённый VK-токен и отменить ваши незавершённые рассылки? История и группы останутся.", [[button("Да, отключить", "disconnect")], [button("Отмена", "home")]])
        if action == "disconnect":
            await self.db.disconnect(user_id)
            return await self.tg.send(user_id, "VK отключён, зашифрованный токен удалён. /connect — подключить заново.")
        await self.require_connection(user)
        if action in ("add", "new"):
            return await self.choose_categories(user_id, "addcat" if action == "add" else "newcat")
        if action == "cats":
            if parts[1] not in ("addcat", "newcat", "categoryview"):
                raise UserError("Неизвестное действие.")
            return await self.choose_categories(user_id, parts[1], max(0, int(parts[2])))
        if action == "categorynew":
            await self.db.state(user_id, "category")
            return await self.tg.send(user_id, "Введите название новой категории.")
        if action == "categoryview":
            return await self.show_groups(user_id, category=int(parts[1]))
        if action == "addcat":
            category = int(parts[1])
            if not any(row["id"] == category for row in await self.db.categories()):
                raise UserError("Категория не найдена.")
            await self.db.state(user_id, "links", {"category": category})
            return await self.tg.send(user_id, "Пришлите HTTPS-ссылки на открытые сообщества VK — по одной на строку. Можно присылать новые группы сколько нужно, ограничения на число групп в базе нет.\nПример: https://vk.com/название\nЛичные профили, записи, короткие и поддельные домены не принимаются.")
        if action == "approve":
            if user["state"] != "approve_groups" or user["state_data"].get("nonce") != parts[2]:
                raise UserError("Список подтверждения устарел. Добавьте ссылки заново.")
            pending = user["state_data"]
            await self.db.add_groups(user_id, pending["category"], pending["groups"], parts[1])
            await self.db.state(user_id)
            return await self.tg.send(user_id, "Группы добавлены в общий каталог и вашу категорию. Разрешение для других пользователей автоматически не выдаётся.", [[button("Создать объявление", f"newcat:{pending['category']}")]])
        if action == "newcat":
            category = int(parts[1])
            if not await self.db.eligible(user_id, category):
                raise UserError("В категории нет ваших подтверждённых включённых групп. Сначала /add.")
            await self.db.state(user_id, "compose", {"category": category, "body": "", "photos": [], "interval": 10})
            return await self.tg.send(user_id, "Пришлите текст объявления (до 4000 символов). Затем можно добавить до 10 фото. Новый текст заменяет прежний. До отдельного подтверждения ничего в VK не отправляется.")
        if action in ("intervals", "interval"):
            if user["state"] != "compose":
                raise UserError("Сначала создайте черновик: /new.")
            if action == "interval":
                draft = user["state_data"]
                draft["interval"] = interval_value(parts[1])
                await self.db.state(user_id, "compose", draft)
                return await self.preview(await self.db.user(user_id), update_id)
            return await self.tg.send(user_id, "Выберите паузу между отправками в разные группы. Она уменьшает частоту действий, но не гарантирует отсутствие блокировки. Ограничения VK и правил групп имеют приоритет; при ошибках очередь ждёт дольше или останавливается.", [[button(f"{value} секунд", f"interval:{value}") for value in (5, 10)], [button(f"{value} секунд", f"interval:{value}") for value in (15, 30, 60)]])
        if action == "run":
            await self.db.start(user_id, uuid.UUID(parts[1]))
            await self.db.state(user_id)
            return await self.tg.send(user_id, "Подтверждённая рассылка поставлена в очередь. /campaigns — ход работы, пауза и отчёт.")
        if action in ("report", "manual", "pause", "resume_info", "resume", "cancel_info", "cancel"):
            campaign_id = uuid.UUID(parts[1])
            if not await self.db.campaign(user_id, campaign_id):
                raise UserError("Рассылка не найдена.")
            if action == "report":
                return await self.report(user_id, campaign_id)
            if action == "manual":
                return await self.manual(user_id, campaign_id)
            if action == "pause":
                await self.db.pause(user_id, campaign_id)
                return await self.tg.send(user_id, "Очередь приостановлена. Уже начатый запрос может завершиться; результат появится в отчёте.")
            if action == "resume_info":
                return await self.tg.send(user_id, "Продолжить только оставшиеся задания? Запросы с неизвестным результатом будут пропущены, не повторены. Сначала проверьте соответствующие стены вручную. Текст и список групп останутся прежними.", [[button("Продолжить оставшиеся", f"resume:{campaign_id}")]])
            if action == "resume":
                await self.db.start(user_id, campaign_id, resume=True)
                return await self.tg.send(user_id, "Оставшиеся задания возвращены в очередь.")
            if action == "cancel_info":
                return await self.tg.send(user_id, "Отменить оставшиеся задания? Уже опубликованные записи не удаляются; начатый запрос может завершиться.", [[button("Отменить рассылку", f"cancel:{campaign_id}")]])
            await self.db.pause(user_id, campaign_id, cancel=True)
            return await self.tg.send(user_id, "Оставшиеся задания отменены. Фактические результаты доступны в отчёте.")
        if action == "done":
            campaign_id = await self.db.manual_done(user_id, uuid.UUID(parts[1]))
            if not campaign_id:
                raise UserError("Задание уже обработано или не найдено.")
            return await self.manual(user_id, campaign_id)
        if action == "unblock_info":
            return await self.tg.send(user_id, "Сначала самостоятельно устраните причину остановки в VK: CAPTCHA, проверку аккаунта или ограничение. При недействительном токене подключите новый. Нажимая кнопку, вы подтверждаете, что сделали это. Бот не проходит защиту автоматически.", [[button("Устранил в VK → проверить и разрешить", "unblock")]])
        if action == "unblock":
            identity = await self.vk.identity(self.vault.decrypt(user["token_encrypted"]))
            if identity["id"] != user["vk_id"]:
                raise UserError("Подключение изменилось. /connect")
            await self.db.unblock(user_id)
            return await self.tg.send(user_id, "Подтверждение принято. Сохранена дополнительная пауза 60 секунд. Продолжите нужную рассылку в /campaigns. Если VK снова потребует проверку, очередь остановится.")
        if action == "enable":
            await self.db.change_group(user_id, int(parts[1]), int(parts[2]), enabled=bool(int(parts[3])))
            return await self.tg.send(user_id, "Настройка группы обновлена. Уже начатый запрос может завершиться.")
        if action == "minimum":
            group_id, category = int(parts[1]), int(parts[2])
            exists = await self.db.pool.fetchval("SELECT 1 FROM user_groups WHERE user_id=$1 AND group_id=$2 AND category_id=$3", user_id, group_id, category)
            if not exists:
                raise UserError("Группа не найдена.")
            await self.db.state(user_id, "group_interval", {"group": group_id, "category": category})
            return await self.tg.send(user_id, "Введите минимальный интервал группы в секундах (5–86400), учитывая её правила. Он может увеличить паузу между группами и срок следующей публикации в эту же группу. Изменение применяется к новым рассылкам.")
        if action == "gpage":
            return await self.show_groups(user_id, max(0, int(parts[1])), bool(int(parts[2])), int(parts[3]) or None)
        if action == "cpage":
            return await self.show_campaigns(user_id, max(0, int(parts[1])))
        raise UserError("Кнопка устарела. Откройте /start.")
