from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv6Address
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .filesystem import ManagerError


_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE | re.ASCII)
_HOST_PORT = re.compile(r"^(?:[^:/?#]+\.[^:/?#]*|localhost):[0-9]+(?=[/?#]|$)", re.IGNORECASE)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)


def website_url(value: str) -> tuple[str, str]:
    """Return the full saved URL and its key for duplicate detection."""
    value = value.strip()
    if not value:
        raise ManagerError("请输入网站链接。")
    if (any(character.isspace() or ord(character) < 32 for character in value)
            or any(character in value for character in '\\<>"`{}|^')
            or "\x7f" in value or re.search(r"%(?![0-9a-fA-F]{2})", value)):
        raise ManagerError("网站链接含有无效字符，请检查后重试。")
    scheme = _SCHEME.match(value)
    if scheme is None or _HOST_PORT.match(value):
        value = "https:" + value if value.startswith("//") else "https://" + value
    elif scheme[0].lower() not in ("http:", "https:"):
        raise ManagerError("仅支持 HTTP 或 HTTPS 网站链接。")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        if not host or not parsed.netloc or parsed.netloc.count("@") > 1:
            raise ValueError("invalid authority")
        authority = parsed.netloc.rsplit("@", 1)[-1]
        if authority.startswith("["):
            host = "[" + str(IPv6Address(host)) + "]"
            if not re.fullmatch(r"\[[^\]]+\](?::[0-9]*)?", authority):
                raise ValueError("invalid IPv6 authority")
        else:
            host = host.encode("idna").decode("ascii").lower()
            if len(host) > 254 or not all(_HOST_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")):
                raise ValueError("invalid host")
        default_port = 443 if parsed.scheme == "https" else 80
        netloc = f"{host}:{port}" if port is not None and port != default_port else host
        if "@" in parsed.netloc:
            netloc = parsed.netloc.rsplit("@", 1)[0] + "@" + netloc
    except (ValueError, UnicodeError) as exc:
        raise ManagerError("请输入有效的 HTTP 或 HTTPS 地址。") from exc
    return value, urlunsplit((parsed.scheme, netloc, parsed.path or "/", parsed.query, parsed.fragment))


def website_fields(name, url, description):
    name = name.strip()
    if not name:
        raise ManagerError("请输入网站名称。")
    url, key = website_url(url)
    return name, url, description, key


@dataclass(frozen=True)
class Website:
    id: str
    name: str
    url: str
    description: str
    created_at: str
    updated_at: str
    url_key: str


_FIELDS = "id, name, url, description, created_at, updated_at, url_key"


class WebsiteStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def list(self) -> list[Website]:
        return [Website(*row) for row in self.db.execute(f"SELECT {_FIELDS} FROM resource_website ORDER BY rowid")]

    def save(self, name, url, description, website_id=None) -> Website:
        name, url, description, key = website_fields(name, url, description)
        now = datetime.now(timezone.utc).isoformat()
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM resource_website WHERE url_key = ? AND id IS NOT ?", (key, website_id)
            ).fetchone():
                raise ManagerError("此网站链接已收藏。")
            if website_id is None:
                website_id = uuid4().hex
                self.db.execute(f"""INSERT INTO resource_website ({_FIELDS})
                    VALUES (?, ?, ?, ?, ?, ?, ?)""", (website_id, name, url, description, now, now, key))
            else:
                updated = self.db.execute("""UPDATE resource_website
                    SET name = ?, url = ?, description = ?, updated_at = ?, url_key = ? WHERE id = ?""",
                    (name, url, description, now, key, website_id))
                if updated.rowcount != 1:
                    raise ManagerError("网站记录已不存在。")
            return Website(*self.db.execute(
                f"SELECT {_FIELDS} FROM resource_website WHERE id = ?", (website_id,)
            ).fetchone())

    def delete(self, website_id):
        with self.db:
            removed = self.db.execute("DELETE FROM resource_website WHERE id = ?", (website_id,))
            if removed.rowcount != 1:
                raise ManagerError("网站记录已不存在。")
