"""Upgrade the installed-file-only schema without changing deployed files."""

from pathlib import Path
import os
import sqlite3
import shutil
from uuid import uuid4

from .archives import archive_digest, archive_relative
from .filesystem import ManagerError, copy_digest, file_matches, target_path
from .game_identity import SCHEMA as IDENTITY_SCHEMA
from .save_backup import SCHEMA as SAVE_SCHEMA


VERSION = 10
UPGRADE = """
ALTER TABLE package ADD COLUMN archive_digest TEXT;
ALTER TABLE package ADD COLUMN original_name TEXT;
ALTER TABLE package ADD COLUMN cache_ready INTEGER NOT NULL DEFAULT 1;
CREATE UNIQUE INDEX resource_archive ON package(archive_digest)
    WHERE kind = 'resource' AND archive_digest IS NOT NULL;
CREATE TABLE payload_file (
    package_id TEXT NOT NULL REFERENCES package(id) ON DELETE CASCADE,
    cache_name TEXT NOT NULL,
    slot TEXT NOT NULL CHECK (slot IN ('A', 'B', 'C')),
    relative TEXT NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    PRIMARY KEY (package_id, cache_name)
);
CREATE TABLE deployment (
    package_id TEXT NOT NULL REFERENCES package(id) ON DELETE CASCADE,
    slot TEXT NOT NULL CHECK (slot IN ('A', 'B', 'C')),
    root TEXT NOT NULL,
    PRIMARY KEY (package_id, slot)
);
CREATE INDEX installed_slot ON installed_file(slot, root);
INSERT INTO payload_file SELECT package_id, cache_name, slot, relative, digest, size FROM installed_file;
INSERT INTO deployment SELECT package_id, slot, MIN(root) FROM installed_file GROUP BY package_id, slot;
"""
ASSETS = (
    """CREATE TABLE original_archive (
        package_id TEXT PRIMARY KEY REFERENCES package(id) ON DELETE CASCADE,
        path TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL CHECK (size >= 0)
    )""",
    """CREATE TABLE asset_cleanup (
        area TEXT NOT NULL CHECK (area IN ('payloads', 'resources', 'core')),
        package_id TEXT NOT NULL,
        PRIMARY KEY (area, package_id)
    )""",
    """CREATE TABLE appearance (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        theme TEXT NOT NULL CHECK (theme IN ('light', 'dark'))
    )""",
)
GAMES = (
    """CREATE TABLE game (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE package_game (
        package_id TEXT PRIMARY KEY REFERENCES package(id) ON DELETE CASCADE,
        game_id TEXT NOT NULL REFERENCES game(id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX package_game_owner ON package_game(game_id)",
)
SOURCES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS package_game_membership ON package_game(game_id, package_id)",
    """CREATE TABLE game_source (
        game_id TEXT PRIMARY KEY REFERENCES game(id) ON DELETE CASCADE,
        package_id TEXT NOT NULL UNIQUE,
        FOREIGN KEY (game_id, package_id) REFERENCES package_game(game_id, package_id) ON DELETE CASCADE
    )""",
    """CREATE VIEW game_deployer AS
       SELECT pg.game_id, pg.package_id FROM package_game pg JOIN deployment d USING (package_id)
       UNION
       SELECT pg.game_id, pg.package_id FROM package_game pg JOIN installed_file i USING (package_id)""",
)
WEBSITES = (
    """CREATE TABLE resource_website (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        url TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        url_key TEXT NOT NULL UNIQUE
    )""",
)


def version(db: sqlite3.Connection) -> int:
    current = db.execute("PRAGMA user_version").fetchone()[0]
    if current > VERSION:
        raise ManagerError("数据来自更新的 steamX 版本，请使用相应版本打开。")
    return current


def _backup(db: sqlite3.Connection, data: Path, next_version: int) -> Path:
    backup = data / f"manager.pre-v{next_version}-{uuid4().hex}.sqlite3"
    target = sqlite3.connect(backup)
    try:
        db.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ManagerError("数据库备份未通过完整性检查。")
    except Exception:
        target.close()
        backup.unlink(missing_ok=True)
        raise
    target.close()
    return backup


def _cache_legacy_core(db: sqlite3.Connection, cache: Path, key: str) -> Path | None:
    if len(key) != 32 or any(char not in "0123456789abcdef" for char in key):
        return None
    rows = db.execute("SELECT * FROM installed_file WHERE package_id = ?", (key,)).fetchall()
    destination = cache / key
    if not rows or destination.exists():
        return None
    staged = cache / f".migration-{uuid4().hex}"
    staged.mkdir()
    try:
        for row in rows:
            if not row["cache_name"].isascii() or not row["cache_name"].isdigit():
                return None
            source = target_path(row["root"], row["relative"])
            owner = row["device"], row["inode"]
            if not file_matches(source, row["digest"], row["size"], owner):
                return None
            with source.open("rb") as incoming, (staged / row["cache_name"]).open("xb") as output:
                if copy_digest(incoming, output, limit=row["size"]) != (row["digest"], row["size"]):
                    return None
                output.flush()
                os.fsync(output.fileno())
        staged.rename(destination)
        return destination
    except (OSError, ManagerError):
        # Legacy builds stored only deployed core files. An incomplete or
        # unreadable set can still be tracked/uninstalled using its old records.
        return None
    finally:
        shutil.rmtree(staged, ignore_errors=True)


def migrate(db: sqlite3.Connection, data: Path, cache: Path, *, existing: bool) -> None:
    current = version(db)
    if current == VERSION:
        return
    backup = _backup(db, data, max(2, current + 1)) if existing else None
    recovered = None
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if current < 2:
                recovered = _upgrade_legacy(db, cache)
            if current < 3:
                for statement in ASSETS:
                    db.execute(statement)
                _register_existing_archives(db, data)
            if current < 4:
                _upgrade_games(db)
            if current < 5:
                for statement in SOURCES:
                    db.execute(statement)
                db.execute("""INSERT INTO game_source
                    SELECT game_id, MIN(package_id) FROM package_game GROUP BY game_id HAVING COUNT(*) = 1""")
                db.execute("""INSERT OR IGNORE INTO game_source
                    SELECT game_id, MIN(package_id) FROM game_deployer GROUP BY game_id HAVING COUNT(*) = 1""")
            if current < 6:
                for statement in WEBSITES:
                    db.execute(statement)
            db.execute(IDENTITY_SCHEMA)
            for statement in SAVE_SCHEMA:
                db.execute(statement)
            if "pattern" not in {row[1] for row in db.execute("PRAGMA table_info(save_path)")}:
                db.execute("ALTER TABLE save_path ADD COLUMN pattern TEXT NOT NULL DEFAULT ''")
            db.execute(f"PRAGMA user_version = {VERSION}")
    except Exception as exc:
        if recovered is not None:
            shutil.rmtree(recovered, ignore_errors=True)
        suffix = f"\n原始记录已保留，备份：{backup}" if backup else ""
        raise ManagerError(f"数据库升级失败：{exc}{suffix}") from exc


def _upgrade_games(db):
    for statement in GAMES:
        db.execute(statement)
    packages = db.execute(
        "SELECT id, name, created_at FROM package WHERE kind = 'resource' ORDER BY rowid"
    ).fetchall()
    for package_id, name, created in packages:
        game_id = uuid4().hex
        db.execute("INSERT INTO game VALUES (?, ?, ?, ?)",
                   (game_id, name if name.strip() else "未命名游戏", created, created))
        db.execute("INSERT INTO package_game VALUES (?, ?)", (package_id, game_id))


def _upgrade_legacy(db, cache):
    inconsistent = db.execute(
        """SELECT 1 FROM installed_file GROUP BY package_id, slot
           HAVING COUNT(DISTINCT root) > 1 LIMIT 1"""
    ).fetchone()
    if inconsistent:
        raise ManagerError("发现同组多安装目录的数据，无法无损升级。")
    for statement in UPGRADE.strip().rstrip(";").split(";"):
        db.execute(statement)
    core = db.execute("SELECT id FROM package WHERE kind = 'core'").fetchone()
    if core:
        recovered = _cache_legacy_core(db, cache, core["id"])
        if not recovered:
            db.execute("UPDATE package SET cache_ready = 0 WHERE id = ?", (core["id"],))
        return recovered
    return None


def _register_existing_archives(db, data):
    packages = db.execute(
        """SELECT id, kind, original_name, archive_digest FROM package
           WHERE original_name IS NOT NULL AND archive_digest IS NOT NULL"""
    ).fetchall()
    for key, kind, name, expected in packages:
        try:
            relative = archive_relative(kind, key, name)
            path = target_path(str(data), relative)
            if not path.is_file():
                continue
            digest, size = archive_digest(path)
        except (OSError, ManagerError):
            continue
        if digest == expected:
            db.execute("INSERT INTO original_archive VALUES (?, ?, ?)", (key, relative, size))
