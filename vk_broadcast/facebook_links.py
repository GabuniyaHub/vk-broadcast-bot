import re
from urllib.parse import urlsplit

from .domain import UserError

UNCATEGORIZED = "Без категории"
FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "mbasic.facebook.com"}
GROUP_PATH = re.compile(r"/groups/([A-Za-z0-9][A-Za-z0-9_.-]{0,99})/?")
GROUP_LIST_PAGES = {
    "browse", "create", "discover", "feed", "joins", "notifications", "search", "your_groups",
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


def group_batch(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise UserError("Пришлите хотя бы одну ссылку на группу Facebook.")
    category = UNCATEGORIZED
    if not re.match(r"(?:[a-z][a-z0-9+.-]*:|//|www\.|(?:[a-z]+\.)?facebook\.com/)", lines[0], re.I):
        category = " ".join(lines.pop(0).split())
        if len(category) > 60:
            raise UserError("Название категории должно быть от 1 до 60 символов.")
    links = " ".join(lines).split()
    if not 1 <= len(links) <= 20:
        raise UserError("Пришлите от 1 до 20 прямых ссылок на группы Facebook.")
    return category, list(dict.fromkeys(group_slug(link) for link in links))
