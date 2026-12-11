"""SQLite identity mapping. The existing game name remains a local alias."""

from datetime import datetime, timezone

from .filesystem import ManagerError
from .steam_metadata import MAX_APPID, SteamGame


SCHEMA = """CREATE TABLE IF NOT EXISTS game_steam (
    game_id TEXT PRIMARY KEY REFERENCES game(id) ON DELETE CASCADE,
    appid INTEGER NOT NULL UNIQUE CHECK (appid BETWEEN 1 AND 4294967295),
    zh_name TEXT NOT NULL, en_name TEXT NOT NULL, app_type TEXT NOT NULL CHECK (app_type = 'game'),
    cover_url TEXT NOT NULL, cover_ref TEXT NOT NULL,
    prefer_official INTEGER NOT NULL CHECK (prefer_official IN (0, 1)),
    source TEXT NOT NULL, updated_at TEXT NOT NULL
)"""


class GameIdentity:
    def __init__(self, db):
        self.db = db

    def all(self):
        return {row["game_id"]: row for row in self.db.execute("SELECT * FROM game_steam")}

    def get(self, game_id):
        return self.db.execute("SELECT * FROM game_steam WHERE game_id = ?", (game_id,)).fetchone()

    def owner(self, appid):
        row = self.db.execute("SELECT game_id FROM game_steam WHERE appid = ?", (appid,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def game(row):
        return SteamGame(*(row[key] for key in
                           ("appid", "zh_name", "en_name", "app_type", "cover_url", "cover_ref", "source")))

    def put(self, game_id, steam, *, prefer_official=None):
        if (steam.app_type != "game" or not 0 < steam.appid <= MAX_APPID or not steam.name.strip()):
            raise ManagerError("只能关联经核验的 Steam 游戏本体。")
        if self.owner(steam.appid) not in (None, game_id):
            raise ManagerError(f"AppID {steam.appid} 已关联另一个游戏，请确认合并范围。")
        previous = self.get(game_id)
        if prefer_official is None:
            prefer_official = previous["prefer_official"] if previous else False
        previous_identity = previous if previous and previous["appid"] == steam.appid else None
        zh_name = steam.zh_name or (previous_identity["zh_name"] if previous_identity else "")
        en_name = steam.en_name or (previous_identity["en_name"] if previous_identity else "")
        cover_url = steam.cover_url or (previous_identity["cover_url"] if previous_identity else "")
        cover = steam.cover_ref or (previous_identity["cover_ref"] if previous_identity else "")
        self.db.execute("""INSERT INTO game_steam VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_id) DO UPDATE SET appid=excluded.appid, zh_name=excluded.zh_name,
                en_name=excluded.en_name, app_type=excluded.app_type, cover_url=excluded.cover_url,
                cover_ref=excluded.cover_ref, prefer_official=excluded.prefer_official,
                source=excluded.source, updated_at=excluded.updated_at""",
            (game_id, steam.appid, zh_name, en_name, steam.app_type, cover_url, cover,
             int(prefer_official), steam.source, datetime.now(timezone.utc).isoformat()))

    def display_official(self, game_id, enabled):
        self.db.execute("UPDATE game_steam SET prefer_official=? WHERE game_id=?", (int(enabled), game_id))
