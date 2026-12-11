from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import os
import sqlite3
from string import ascii_lowercase, ascii_uppercase
from tempfile import TemporaryDirectory
from uuid import uuid4

from .archives import ARCHIVE_AREAS, ArchiveStore, archive_digest, archive_relative
from .filesystem import (
    ManagerError, UnsafePath, check_directories,
    file_matches, file_stat, identity, local_directory, target_path, unpack,
)
from .migration import migrate, version
from .game_identity import GameIdentity
from .save_backup import SaveStore
from .transactions import FileTransactions
from .websites import WebsiteStore


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    slot TEXT PRIMARY KEY CHECK (slot IN ('A', 'B', 'C')),
    directory TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS package (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('resource', 'core')),
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS installed_core ON package(kind) WHERE kind = 'core';
CREATE TABLE IF NOT EXISTS installed_file (
    package_id TEXT NOT NULL REFERENCES package(id) ON DELETE CASCADE,
    cache_name TEXT NOT NULL,
    slot TEXT NOT NULL,
    root TEXT NOT NULL,
    relative TEXT NOT NULL,
    target_key TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    device TEXT NOT NULL,
    inode TEXT NOT NULL,
    PRIMARY KEY (package_id, cache_name)
);
CREATE TABLE IF NOT EXISTS operation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    committed INTEGER NOT NULL CHECK (committed IN (0, 1))
);
CREATE TABLE IF NOT EXISTS action (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('put', 'remove')),
    root TEXT NOT NULL,
    relative TEXT NOT NULL,
    side TEXT NOT NULL,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    device TEXT NOT NULL,
    inode TEXT NOT NULL
);
"""

SLOT_LABELS = {"A": "Lua", "B": "Manifest", "C": "核心组件"}
STATUS_LABELS = {
    "absent": "不包含", "inactive": "未安装", "installed": "已安装", "missing": "文件丢失",
    "partial_missing": "部分丢失", "changed": "文件已变更", "unreadable": "无法读取",
    "partial_install": "部分安装", "superseded": "已被覆盖",
}
ABNORMAL = {"missing", "partial_missing", "changed", "unreadable", "partial_install", "superseded"}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class DuplicateArchive(ManagerError):
    pass


ENGLISH_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)


def normalize_game_name(name):
    return name.strip().translate(ENGLISH_CASE)


def matching_games(games, name, *, excluding=()):
    normalized = normalize_game_name(name)
    return [game for game in games if game["id"] not in excluding
            and normalize_game_name(game["name"]) == normalized]


def summarize_group(total: int, root: str | None, counts: Counter) -> dict:
    if not total:
        state = "absent"
    elif root is None:
        state = "inactive"
    elif counts["unreadable"]:
        state = "unreadable"
    elif counts["changed"]:
        state = "changed"
    elif counts["missing"]:
        state = "missing" if counts["missing"] == total else "partial_missing"
    elif not counts["ok"]:
        state = "superseded"
    elif counts["ok"] < total:
        state = "partial_install"
    else:
        state = "installed"
    return {"state": state, "label": STATUS_LABELS[state], "count": total, "root": root,
            "counts": dict(counts), "expected": root is not None}


@dataclass(frozen=True)
class Result:
    count: int
    protected: tuple[str, ...] = ()
    game_id: str | None = None
    package_id: str | None = None


def default_data_directory() -> Path:
    override = os.getenv("RESOURCE_MANAGER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "ResourceManager"
    return Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "resource-manager"


def read_persisted_theme(data: Path) -> str:
    """Read the saved theme without taking the library lock or running migrations."""
    database = Path(data) / "manager.sqlite3"
    if not database.is_file():
        return "light"
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return "light"
    try:
        row = connection.execute("SELECT theme FROM appearance WHERE id = 1").fetchone()
    except sqlite3.Error:
        return "light"
    finally:
        connection.close()
    theme = row[0] if row else "light"
    return theme if theme in ("light", "dark") else "light"


def lock_work_directory(path: Path):
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if path.stat().st_size == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise ManagerError("同一数据目录已被占用。请关闭其他工具窗口后重试。") from exc
    return handle


class Manager:
    def __init__(self, data: Path) -> None:
        self.data = data.resolve()
        self.cache = self.data / "payloads"
        check_directories(self.cache, create=True)
        self.lock = lock_work_directory(self.data / "manager.lock")
        self.observations = {}
        self.audit_offset = 0
        try:
            self.db = sqlite3.connect(self.data / "manager.sqlite3")
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.execute("PRAGMA synchronous = FULL")
            version(self.db)
            existing = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'package'"
            ).fetchone() is not None
            self.db.executescript(SCHEMA)
            self.transactions = FileTransactions(self.db)
            self.transactions.recover()
            migrate(self.db, self.data, self.cache, existing=existing)
            self.identity = GameIdentity(self.db)
            self.websites = WebsiteStore(self.db)
            self.archives = ArchiveStore(self.data, self.db)
            self.archives.clean_pending()
            self.saves = SaveStore(self.data, self.db, self.transactions)
            self.saves.clean_staging()
        except Exception:
            if hasattr(self, "db"):
                self.db.close()
            self.lock.close()
            raise

    def close(self) -> None:
        try:
            self.db.close()
        finally:
            self.lock.close()

    def settings(self) -> dict[str, str]:
        result = dict.fromkeys(("A", "B", "C"), "")
        result.update(self.db.execute("SELECT slot, directory FROM settings").fetchall())
        return result

    def theme(self) -> str:
        row = self.db.execute("SELECT theme FROM appearance WHERE id = 1").fetchone()
        return row["theme"] if row else "light"

    def save_theme(self, theme: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO appearance VALUES (1, ?)", (theme,))

    def save_settings(self, values: dict[str, str]) -> None:
        directories = []
        for slot in ("A", "B", "C"):
            value = values[slot].strip()
            if value:
                path = local_directory(value)
                if path.is_relative_to(self.data):
                    raise ManagerError("部署目录不能位于工具的数据目录内。")
                value = str(path)
            directories.append((slot, value))
        with self.db:
            self.db.executemany(
                """INSERT INTO settings VALUES (?, ?)
                   ON CONFLICT(slot) DO UPDATE SET directory = excluded.directory""",
                directories,
            )

    def _files(self, package_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM installed_file WHERE package_id = ? ORDER BY slot, relative", (package_id,)
        ).fetchall()

    def _payloads(self, package_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM payload_file WHERE package_id = ? ORDER BY slot, relative", (package_id,)
        ).fetchall()

    def _roots(self, package_id: str) -> dict[str, str]:
        return dict(self.db.execute(
            "SELECT slot, root FROM deployment WHERE package_id = ?", (package_id,)
        ).fetchall())

    def _package(self, package_id: str, kind: str) -> sqlite3.Row:
        package = self.db.execute(
            "SELECT * FROM package WHERE id = ? AND kind = ?", (package_id, kind)
        ).fetchone()
        if package is None:
            raise ManagerError("找不到该包记录。请刷新列表后重试。")
        return package

    def _core(self) -> sqlite3.Row:
        package = self.db.execute("SELECT * FROM package WHERE kind = 'core'").fetchone()
        if package is None:
            raise ManagerError("请先导入核心包。")
        return package

    @staticmethod
    def _inspect(item) -> tuple[str, Path]:
        path = Path(item["root"]) / item["relative"]
        try:
            path = target_path(item["root"], item["relative"])
            if file_stat(path) is None:
                return "missing", path
            if file_matches(path, item["digest"], item["size"], (item["device"], item["inode"])):
                return "ok", path
            return "changed", path
        except UnsafePath:
            return "changed", path
        except OSError:
            return "unreadable", path

    def _observed(self, item, mode: str, audit: set) -> str:
        key = (item["package_id"], item["cache_name"])
        previous = self.observations.get(key)
        if mode in ("watch", "audit") and item["slot"] != "B" and previous is not None:
            return previous[1]
        try:
            path = target_path(item["root"], item["relative"])
            info = file_stat(path)
            if info is None:
                self.observations[key] = (None, "missing")
                return "missing"
            signature = (
                str(path), item["device"], item["inode"], item["digest"],
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            )
        except UnsafePath:
            self.observations[key] = (None, "changed")
            return "changed"
        except OSError:
            self.observations[key] = (None, "unreadable")
            return "unreadable"
        if mode != "full" and key not in audit and previous and previous[0] == signature:
            return previous[1]
        state = self._inspect(item)[0]
        self.observations[key] = (signature if state != "unreadable" else None, state)
        return state

    def _watch_paths(self, roots: set[str]) -> list[str]:
        paths = set()
        for root in roots:
            node = Path(root)
            for candidate in (node, *node.parents):
                try:
                    check_directories(candidate)
                    if candidate.is_dir():
                        if candidate != Path(candidate.anchor):
                            paths.add(str(candidate))
                        if candidate != node or candidate == Path(candidate.anchor):
                            break
                except (OSError, UnsafePath):
                    continue
        return sorted(paths)

    def dashboard(self, mode: str = "full") -> dict:
        settings = self.settings()
        installed = self.db.execute("SELECT * FROM installed_file ORDER BY package_id, cache_name").fetchall()
        live = {(item["package_id"], item["cache_name"]) for item in installed}
        self.observations = {key: value for key, value in self.observations.items() if key in live}
        manifests = [(item["package_id"], item["cache_name"]) for item in installed if item["slot"] == "B"]
        audit = set()
        if mode == "audit" and manifests:
            start = self.audit_offset % len(manifests)
            increment = min(8, len(manifests))
            audit = {manifests[(start + index) % len(manifests)] for index in range(increment)}
            self.audit_offset = start + increment
        observed = defaultdict(Counter)
        core_observed = {}
        for item in installed:
            state = self._observed(item, mode, audit)
            observed[(item["package_id"], item["slot"])][state] += 1
            if item["slot"] == "C":
                core_observed[(item["package_id"], item["cache_name"])] = state
        payloads = defaultdict(list)
        for item in self.db.execute("SELECT package_id, slot, relative FROM payload_file ORDER BY relative"):
            payloads[(item["package_id"], item["slot"])].append(item["relative"])
        roots = {(item[0], item[1]): item[2] for item in self.db.execute("SELECT * FROM deployment")}
        deployers = defaultdict(list)
        for game_id, package_id in self.db.execute("SELECT * FROM game_deployer ORDER BY package_id"):
            deployers[game_id].append(package_id)
        selections = dict(self.db.execute("SELECT game_id, package_id FROM game_source"))
        resources = []
        core = None
        for package in self.db.execute(
            """SELECT p.*, a.path AS archive_path, a.size AS archive_size, pg.game_id
               FROM package p LEFT JOIN original_archive a ON a.package_id = p.id
               LEFT JOIN package_game pg ON pg.package_id = p.id
               ORDER BY p.created_at DESC, p.rowid DESC"""
        ).fetchall():
            key = package["id"]
            slots = ("C",) if package["kind"] == "core" else ("A", "B")
            groups = {
                slot: summarize_group(len(payloads[(key, slot)]), roots.get((key, slot)),
                                      observed[(key, slot)])
                for slot in slots
            }
            detail = dict(package)
            receipt = {"path": package["archive_path"], "size": package["archive_size"]}
            ready = bool(receipt["path"]) and self.archives.available(receipt)
            detail["archive_status"] = "已保管" if ready else (
                "归档缺失或不可读" if receipt["path"] else "未保留原始 ZIP"
            )
            detail["can_attach_archive"] = not receipt["path"] and bool(package["archive_digest"])
            detail["groups"] = groups
            detail["count"] = sum(group["count"] for group in groups.values())
            if package["kind"] == "core":
                files = self._core_file_records(key, core_observed, groups["C"]["expected"])
                detail["file_records"] = files
                detail["cache_ready"] = bool(package["cache_ready"] and files and
                                              all(item["cache"] == "ready" for item in files))
                detail["installable"] = detail["cache_ready"] or ready
                detail["directory"] = roots.get((key, "C")) or settings["C"]
                core = detail
            else:
                detail["files"] = {slot: payloads[(key, slot)] for slot in slots}
                resources.append(detail)
        active_ids = {keys[0] for keys in deployers.values() if len(keys) == 1}
        watch_roots = {root for (key, slot), root in roots.items() if slot == "B" and key in active_ids}
        if settings["B"]:
            watch_roots.add(settings["B"])
        by_game = defaultdict(list)
        for entry in resources:
            by_game[entry["game_id"]].append(entry)
        games = []
        identities = self.identity.all()
        for game in self.games():
            game_id = game["id"]
            record = identities.get(game_id)
            if record:
                steam = self.identity.game(record)
                game.update(steam=steam, appid=steam.appid, official_name=steam.name, english_name=steam.en_name,
                            cover_ref=steam.cover_ref,
                            display_name=steam.name if record["prefer_official"] else game["name"])
            packages = by_game[game_id]
            keys = deployers[game_id]
            mixed = len(keys) > 1
            active = keys[0] if len(keys) == 1 else None
            selected = selections.get(game_id)
            by_id = {package["id"]: package for package in packages}
            source = by_id.get(active or selected)
            groups = {}
            for slot in ("A", "B"):
                if mixed:
                    groups[slot] = {"state": "mixed", "label": "待整理来源", "abnormal": True}
                else:
                    group = (source["groups"][slot] if source else summarize_group(
                        any(package["groups"][slot]["count"] for package in packages), None, Counter()
                    ))
                    groups[slot] = {**group, "abnormal": group["state"] in ABNORMAL}
            for package in packages:
                key = package["id"]
                package["source_selected"] = key == selected
                package["source_label"] = (
                    "旧版部署" if mixed and key in keys else
                    "正在使用" if key == active else
                    "待安装" if key == selected else "备用"
                )
            save_status, save_tip = self.saves.presentation(game_id)
            games.append({**game, "packages": packages, "groups": groups, "mixed": mixed,
                          "save_status": save_status, "save_tip": save_tip,
                          "selected_package_id": selected, "active_package_id": active})
        return {"resources": resources, "games": games, "core": core, "settings": settings, "theme": self.theme(),
                "save_root": self.saves.root(),
                "watch_paths": self._watch_paths(watch_roots)}

    def _core_cache_exists(self, package_id: str) -> bool:
        files = self._core_file_records(package_id, {}, False)
        return bool(files) and all(item["cache"] == "ready" for item in files)

    def _core_file_records(self, package_id, observed, expected):
        files = []
        for item in self._payloads(package_id):
            try:
                info = file_stat(target_path(str(self.cache / package_id), item["cache_name"]))
                cache = "missing" if info is None else "ready" if info.st_size == item["size"] else "changed"
            except (OSError, UnsafePath):
                cache = "unreadable"
            state = observed.get((package_id, item["cache_name"]), "untracked" if expected else "inactive")
            files.append({"relative": item["relative"], "size": item["size"],
                          "cache": cache, "deployment": state})
        return files

    def asset_health(self, package_id):
        package = self._package(package_id, "resource")
        receipt = self.archives.receipt(package_id)
        archive_status = "未保留原始 ZIP"
        if receipt:
            try:
                valid = archive_digest(self.archives.path(receipt["path"])) == (
                    package["archive_digest"], receipt["size"]
                )
                archive_status = "SHA-256 校验通过" if valid else "原始 ZIP 校验失败"
            except (OSError, ManagerError):
                archive_status = "原始 ZIP 缺失或无法读取"
        cache_status = "文件清单校验通过"
        for item in self._payloads(package_id):
            try:
                path = target_path(str(self.cache / package_id), item["cache_name"])
                info = file_stat(path)
                if info is None or not file_matches(path, item["digest"], item["size"], identity(info)):
                    cache_status = "缓存缺失或内容损坏"
                    break
            except (OSError, ManagerError):
                cache_status = "缓存无法读取"
                break
        return f"原始 ZIP：{archive_status}\n解包缓存：{cache_status}"

    def edit(self, package_id: str, name: str, url: str, description: str) -> None:
        self._package(package_id, "resource")
        name = name.strip()
        if not name:
            raise ManagerError("请输入资源包名称。")
        with self.db:
            self.db.execute(
                "UPDATE package SET name = ?, url = ?, description = ? WHERE id = ?",
                (name, url.strip(), description.strip(), package_id),
            )

    def games(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM game ORDER BY created_at DESC, rowid DESC"
        )]

    @staticmethod
    def _game_name(name):
        if not name.strip():
            raise ManagerError("请输入游戏名称。")
        return name.strip()

    def _require_game(self, game_id):
        row = self.db.execute("SELECT * FROM game WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            raise ManagerError("找不到目标游戏。请刷新列表后重试。")
        return row

    def game_name(self, game_id):
        game = self._require_game(game_id)
        record = self.identity.get(game_id)
        return self.identity.game(record).name if record and record["prefer_official"] else game["name"]

    def link_steam(self, game_id, steam, *, prefer_official=None):
        self._require_game(game_id)
        with self.db:
            self.identity.put(game_id, steam, prefer_official=prefer_official)

    def use_official_name(self, game_id):
        with self.db:
            self.identity.display_official(game_id, True)

    def complete_steam_history(self, game_id, name, package_ids, steam):
        if (self._require_game(game_id)["name"] != name or self._game_packages(game_id) != package_ids
                or self.identity.get(game_id)):
            raise ManagerError("游戏信息或归属已变更，请重新核对。")
        self.link_steam(game_id, steam, prefer_official=False)

    def resolve_intake(self, game_id, package_id, name, steam):
        if (self._require_game(game_id)["name"] != name or self._game_packages(game_id) != {package_id}
                or self._deployed_sources(game_id) or self.identity.get(game_id)):
            raise ManagerError("资源已被修改或部署，请手动确认归属。")
        owner = self.identity.owner(steam.appid)
        if owner and owner != game_id:
            self.merge_games((game_id, owner), owner, steam=steam)
            return owner
        self.link_steam(game_id, steam, prefer_official=True)
        return game_id

    def _package_game(self, package_id):
        row = self.db.execute("SELECT game_id FROM package_game WHERE package_id = ?", (package_id,)).fetchone()
        if row is None:
            raise ManagerError("找不到资源包的所属游戏。")
        return row[0]

    def _deployed_sources(self, game_id):
        return [row[0] for row in self.db.execute(
            "SELECT package_id FROM game_deployer WHERE game_id = ?", (game_id,)
        )]

    def _selected_source(self, game_id):
        row = self.db.execute("SELECT package_id FROM game_source WHERE game_id = ?", (game_id,)).fetchone()
        return row[0] if row else None

    def _default_source(self, game_id, *, preferred=None):
        members = self._game_packages(game_id)
        choice = next(iter(members)) if len(members) == 1 else preferred
        if choice is not None and choice in members:
            self.db.execute("INSERT OR IGNORE INTO game_source VALUES (?, ?)", (game_id, choice))

    def select_source(self, game_id, package_id):
        with self.db:
            if self._package_game(package_id) != game_id:
                raise ManagerError("该资源包不属于此游戏。")
            self.db.execute("""INSERT INTO game_source VALUES (?, ?)
                ON CONFLICT(game_id) DO UPDATE SET package_id = excluded.package_id""", (game_id, package_id))

    def _active_source(self, game_id):
        sources = self._deployed_sources(game_id)
        if len(sources) > 1:
            raise ManagerError("此游戏存在旧版混合部署。请先使用「整理来源」。")
        return sources[0] if sources else None

    def _unused_game_name(self, name, *, excluding=()):
        name = self._game_name(name)
        if matching_games(self.games(), name, excluding=excluding):
            raise ManagerError(f"已存在同名游戏「{name}」。请选择已有游戏或使用其他名称。")
        return name

    def _assignment(self, game_id, game_name):
        if game_id is not None:
            if game_name is not None:
                raise ManagerError("请选择一个游戏归属。")
            self._require_game(game_id)
            return game_id
        if game_name is None:
            raise ManagerError("请选择所属游戏。")
        game_id = uuid4().hex
        now = timestamp()
        self.db.execute("INSERT INTO game VALUES (?, ?, ?, ?)",
                        (game_id, self._unused_game_name(game_name), now, now))
        return game_id

    def rename_game(self, game_id, name):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._require_game(game_id)
            name = self._unused_game_name(name, excluding=(game_id,))
            self.db.execute("UPDATE game SET name = ?, updated_at = ? WHERE id = ?",
                            (name, timestamp(), game_id))
            self.identity.display_official(game_id, False)

    def move_resource(self, package_id, *, game_id=None, game_name=None):
        target, _ = self.move_resources((package_id,), game_id=game_id, game_name=game_name)
        return target

    def move_resources(self, package_ids, *, game_id=None, game_name=None, expected_origins=None):
        keys = tuple(dict.fromkeys(package_ids))
        if not keys:
            raise ManagerError("请选择要移动的资源包。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            origins = {}
            for package_id in keys:
                self._package(package_id, "resource")
                row = self.db.execute(
                    "SELECT game_id FROM package_game WHERE package_id = ?", (package_id,)
                ).fetchone()
                if row is None or (expected_origins is not None
                                   and expected_origins.get(package_id) != row["game_id"]):
                    raise ManagerError("资源包归属已变化。请刷新后重新选择。")
                origins[package_id] = row["game_id"]
            target = self._assignment(game_id, game_name)
            moving = [key for key in keys if origins[key] != target]
            deployed = {key for origin in set(origins.values()) for key in self._deployed_sources(origin)}
            if deployed.intersection(moving):
                raise ManagerError("正在部署的资源包不可直接移动。请先整理来源或卸载该游戏。")
            self._transfer_packages(moving, target)
            for affected in {target, *origins.values()}:
                self._default_source(affected)
            emptied = tuple(dict(self._require_game(source)) for source in dict.fromkeys(origins.values())
                            if source != target and not self._game_packages(source))
        return target, emptied

    def _transfer_packages(self, package_ids, target):
        package_ids = tuple(package_ids)
        self.db.executemany("DELETE FROM game_source WHERE package_id = ?", ((key,) for key in package_ids))
        self.db.executemany("UPDATE package_game SET game_id = ? WHERE package_id = ?",
                            ((target, key) for key in package_ids))

    def _game_packages(self, game_id):
        return {row[0] for row in self.db.execute(
            "SELECT package_id FROM package_game WHERE game_id = ?", (game_id,)
        )}

    def merge_games(self, game_ids, target, *, name=None, expected_packages=None, steam=None):
        keys = tuple(dict.fromkeys(game_ids))
        if len(keys) < 2 or target not in keys:
            raise ManagerError("请选择至少两个游戏和一个合并目标。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for key in keys:
                self._require_game(key)
            memberships = {key: self._game_packages(key) for key in keys}
            if expected_packages is not None and memberships != expected_packages:
                raise ManagerError("游戏中的资源包已变化。请刷新后重新确认合并范围。")
            deployed = [source for key in keys for source in self._deployed_sources(key)]
            if len(deployed) > 1:
                raise ManagerError("合并会产生多个部署来源。请先整理或卸载相应游戏，保留最多一个部署来源。")
            identities = [self.identity.get(key) for key in keys]
            associated = [record for record in identities if record]
            if steam is None and len({record["appid"] for record in associated}) > 1:
                raise ManagerError("所选游戏拥有不同的 Steam AppID，请先确认正确的 Steam 关联。")
            retained = self.identity.get(target)
            if steam is None and associated and not retained:
                steam = self.identity.game(associated[0])
            if name is not None:
                name = self._unused_game_name(name, excluding=keys)
            sources = [key for key in keys if key != target]
            self._transfer_packages((package for key in sources for package in memberships[key]), target)
            for table in ("save_path", "save_backup", "save_batch"):
                self.db.executemany(f"UPDATE {table} SET game_id=? WHERE game_id=?", ((target, key) for key in sources))
            self.db.executemany("DELETE FROM game WHERE id = ?", ((key,) for key in sources))
            self._default_source(target, preferred=deployed[0] if deployed else None)
            if name is not None:
                self.db.execute("UPDATE game SET name = ?, updated_at = ? WHERE id = ?",
                                (name, timestamp(), target))
                self.identity.display_official(target, False)
            if steam is not None:
                self.identity.put(target, steam, prefer_official=False if name is not None else None)
        return sum(map(len, memberships.values()))

    def delete_game(self, game_id):
        self._require_game(game_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM package_game WHERE game_id = ?", (game_id,)).fetchone():
                raise ManagerError("请先移动或删除该游戏下的资源包。")
            self.db.execute("DELETE FROM game WHERE id = ?", (game_id,))

    def import_resource(self, archive: Path, *, game_id=None, game_name=None, unique_local=False) -> Result:
        if game_id is None and game_name is None:
            game_name = archive.stem
        if unique_local and game_id is None:
            existing = {normalize_game_name(game["name"]) for game in self.games()}
            base = game_name
            number = 2
            while normalize_game_name(game_name) in existing:
                game_name = f"{base} ({number})"
                number += 1
        return self._import(archive, "resource", game_id=game_id, game_name=game_name)

    def import_core(self, archive: Path, *, replace: bool = False) -> Result:
        old = self.db.execute("SELECT id FROM package WHERE kind = 'core'").fetchone()
        if old and self._roots(old["id"]):
            raise ManagerError("当前核心组件仍有部署记录，请先关闭。")
        if old and not replace:
            raise ManagerError("已有核心包，请使用「更换核心包」。")
        return self._import(archive, "core", old["id"] if old else None)

    def _import(self, archive: Path, kind: str, old_id: str | None = None, *,
                game_id=None, game_name=None) -> Result:
        self.transactions.recover()
        self.archives.clean_pending()
        key = uuid4().hex
        directory = self.cache / key
        area = ARCHIVE_AREAS[kind]
        relative = archive_relative(kind, key, archive.name)
        with self.db:
            self.archives.queue_cleanup(area, key)
            self.archives.queue_cleanup("payloads", key)
        try:
            digest, size = self.archives.copy(archive, relative)
            if kind == "resource" and self.db.execute(
                "SELECT 1 FROM package WHERE kind = 'resource' AND archive_digest = ?", (digest,)
            ).fetchone():
                raise DuplicateArchive("相同 ZIP 已在资源库中。历史资源可使用「补充原始 ZIP」。")
            directory.mkdir()
            payloads = unpack(self.archives.path(relative), directory, core=kind == "core")
            with self.db:
                if old_id:
                    self._queue_asset_removal("core", old_id)
                    self.db.execute("DELETE FROM package WHERE id = ?", (old_id,))
                self.db.execute(
                    """INSERT INTO package (id, kind, name, created_at, archive_digest, original_name)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (key, kind, archive.stem, timestamp(), digest, archive.name),
                )
                if kind == "resource":
                    game_id = self._assignment(game_id, game_name)
                    self.db.execute("INSERT INTO package_game VALUES (?, ?)", (key, game_id))
                    self._default_source(game_id)
                self.db.executemany(
                    "INSERT INTO payload_file VALUES (?, ?, ?, ?, ?, ?)",
                    [(key, item.cache_name, item.slot, item.relative, item.digest, item.size)
                     for item in payloads],
                )
                self.db.execute("INSERT INTO original_archive VALUES (?, ?, ?)", (key, relative, size))
                self.db.execute("DELETE FROM asset_cleanup WHERE package_id = ?", (key,))
        finally:
            self.archives.clean_pending()
        return Result(len(payloads), game_id=game_id, package_id=key)

    def attach_archive(self, package_id: str, archive: Path) -> Result:
        package = self.db.execute("SELECT * FROM package WHERE id = ?", (package_id,)).fetchone()
        if not package or not package["archive_digest"] or not package["original_name"]:
            raise ManagerError("此记录缺少原始 ZIP 摘要，无法确认归档身份。")
        if self.archives.receipt(package_id) is not None:
            raise ManagerError("该资源已登记原始 ZIP。")
        self.archives.clean_pending()
        kind = package["kind"]
        relative = archive_relative(kind, package_id, package["original_name"])
        managed = self.archives.path(relative)
        # A file may have been placed in the expected location by the owner.
        # Only register it when the supplied candidate and the managed copy match.
        if managed.parent.exists():
            digest, size = archive_digest(archive)
            if (digest != package["archive_digest"] or archive_digest(managed) != (digest, size)):
                raise ManagerError("原始 ZIP 摘要与历史记录不符。")
            with self.db:
                self.db.execute("INSERT INTO original_archive VALUES (?, ?, ?)", (package_id, relative, size))
            return Result(1)
        with self.db:
            self.archives.queue_cleanup(ARCHIVE_AREAS[kind], package_id)
        try:
            digest, size = self.archives.copy(archive, relative)
            if digest != package["archive_digest"]:
                raise ManagerError("原始 ZIP 摘要与历史记录不符。")
            with self.db:
                self.db.execute("INSERT INTO original_archive VALUES (?, ?, ?)", (package_id, relative, size))
                self.db.execute("DELETE FROM asset_cleanup WHERE package_id = ?", (package_id,))
        finally:
            self.archives.clean_pending()
        return Result(1)

    def _ensure_payload_cache(self, package_id: str, required) -> None:
        directory = self.cache / package_id
        missing = []
        for item, source in required:
            info = file_stat(source)
            if info is None or not file_matches(source, item["digest"], item["size"], identity(info)):
                missing.append((item, source))
        if not missing:
            return
        receipt = self.archives.receipt(package_id)
        if not self.archives.available(receipt):
            raise ManagerError(f"本地资源缓存缺失或已损坏：{missing[0][0]['relative']}。请补充匹配的原始 ZIP。")
        package = self.db.execute("SELECT kind, archive_digest FROM package WHERE id = ?", (package_id,)).fetchone()
        archive = self.archives.path(receipt["path"])
        if archive_digest(archive) != (package["archive_digest"], receipt["size"]):
            raise ManagerError("原始 ZIP 校验失败，无法重建缓存。")
        with TemporaryDirectory(prefix="rebuild-", dir=self.data) as temporary:
            scratch = Path(temporary)
            payloads = unpack(archive, scratch, core=package["kind"] == "core")
            rebuilt = {(item.slot, item.relative): item for item in payloads}
            expected = {(item["slot"], item["relative"]): (item["digest"], item["size"])
                        for item in self._payloads(package_id)}
            if {(slot, name): (item.digest, item.size) for (slot, name), item in rebuilt.items()} != expected:
                raise ManagerError("原始 ZIP 的内容与资源清单不符，无法重建缓存。")
            check_directories(directory, create=True)
            for item, source in missing:
                payload = rebuilt[item["slot"], item["relative"]]
                file_stat(source)
                os.replace(scratch / payload.cache_name, source)

    def install_resource(self, package_id: str, slots: tuple[str, ...] = ("A", "B")) -> Result:
        self._package(package_id, "resource")
        return self.install_game(self._package_game(package_id), slots, expected_source=package_id)

    def install_game(self, game_id, slots=("A", "B"), *, expected_source=None):
        self._require_game(game_id)
        active = self._active_source(game_id)
        package_id = self._selected_source(game_id)
        if package_id is None or (expected_source is not None and expected_source != package_id):
            raise ManagerError("请先选定此游戏要安装的资源来源。")
        retired = (active,) if active is not None and active != package_id else ()
        return self._deploy(package_id, slots, retired=retired)

    def organize_game(self, game_id, package_id):
        sources = self._deployed_sources(game_id)
        if len(sources) < 2 or self._selected_source(game_id) != package_id:
            raise ManagerError("请刷新列表并选定要保留的资源来源。")
        intended = self._roots(package_id)
        slots = tuple(slot for slot in ("A", "B") if slot in intended) or ("A", "B")
        return self._deploy(package_id, slots, retired=tuple(key for key in sources if key != package_id))

    def install_core(self) -> Result:
        package = self._core()
        if (not self._core_cache_exists(package["id"])
                and not self.archives.available(self.archives.receipt(package["id"]))):
            raise ManagerError("本地核心包不可用。请在关闭后重新导入或更换核心包。")
        return self._deploy(package["id"], ("C",))

    def core_deployment(self):
        key = self._core()["id"]
        return key, self._roots(key), self._files(key)

    def core_deployment_intact(self, saved):
        key, roots, files = saved
        return (not self.core_transaction_pending() and self.core_deployment() == saved
                and "C" in roots and bool(files) and len(files) == len(self._payloads(key))
                and all(self._inspect(item)[0] == "ok" for item in files))

    def core_transaction_pending(self):
        return bool(self.db.execute("SELECT 1 FROM operation UNION ALL SELECT 1 FROM action LIMIT 1").fetchone())

    def _destination(self, root: str, relative: str) -> tuple[Path, str]:
        target = target_path(root, relative)
        if target.is_relative_to(self.data):
            raise ManagerError(f"部署路径与工具的数据目录冲突：{target}")
        return target, os.path.normcase(str(target))

    def _deploy(self, package_id: str, slots: tuple[str, ...], *, recover_only=False,
                owned_only=False, retired=()) -> Result:
        self.transactions.recover()
        inventory = [item for item in self._payloads(package_id) if item["slot"] in slots]
        roots = self._roots(package_id)
        if recover_only:
            inventory = [item for item in inventory if item["slot"] in roots]
        if not inventory:
            if retired:
                raise ManagerError("所选来源不包含本次要安装的文件，原部署已保留。")
            return Result(0)
        existing = {item["cache_name"]: item for item in self._files(package_id)}
        configured = self.settings()
        prepared = {}
        planned = []
        seen = set()
        for payload in inventory:
            item = dict(payload)
            slot = item["slot"]
            previous = existing.get(item["cache_name"])
            # Restore All repairs current installations, not a former owner's
            # claims. Explicit install/recovery may take ownership again.
            if owned_only and (previous is None or self._inspect(previous)[0] == "ok"):
                continue
            if slot not in prepared:
                root = roots.get(slot)
                if root is None:
                    if not configured[slot]:
                        raise ManagerError(f"请先在设置中配置{SLOT_LABELS[slot]}目录。")
                    root = str(local_directory(configured[slot]))
                prepared[slot] = root
            item["root"] = prepared[slot]
            target, key = self._destination(item["root"], item["relative"])
            item["target_key"] = key
            if previous is not None and previous["target_key"] != key:
                raise ManagerError(f"安装记录与本地清单不符：{target}")
            if key in seen:
                raise ManagerError(f"多个条目指向同一个部署文件：{target}")
            seen.add(key)
            source = target_path(str(self.cache / package_id), item["cache_name"])
            planned.append((item, source))
        if not planned:
            return Result(0)
        self._ensure_payload_cache(package_id, planned)
        removable, protected = self._removal_plan(retired, ("A", "B"), except_targets=seen)
        with self.transactions.operation():
            for item in removable:
                self.transactions.remove(item)
            for item, source in planned:
                item["device"], item["inode"] = self.transactions.publish(item, source)
            with self.db:
                for key in retired:
                    self._clear_deployment(key, ("A", "B"))
                self.db.executemany(
                    "INSERT OR IGNORE INTO deployment VALUES (?, ?, ?)",
                    [(package_id, slot, root) for slot, root in prepared.items()],
                )
                self.db.executemany(
                    """INSERT INTO installed_file VALUES (
                        :package_id, :cache_name, :slot, :root, :relative,
                        :target_key, :digest, :size, :device, :inode
                    ) ON CONFLICT(target_key) DO UPDATE SET
                        package_id = excluded.package_id, cache_name = excluded.cache_name,
                        slot = excluded.slot, root = excluded.root, relative = excluded.relative,
                        digest = excluded.digest, size = excluded.size,
                        device = excluded.device, inode = excluded.inode""",
                    [item for item, _ in planned],
                )
                self.transactions.mark_committed()
        return Result(len(planned), tuple(protected))

    def recover_manifests(self, package_id: str, *, owned_only=False) -> Result:
        self._package(package_id, "resource")
        if self._active_source(self._package_game(package_id)) != package_id:
            return Result(0)
        return self._deploy(package_id, ("B",), recover_only=True, owned_only=owned_only)

    def manifest_deployments(self) -> list[str]:
        return [row[0] for row in self.db.execute(
            """SELECT d.package_id FROM deployment d JOIN
               (SELECT MIN(package_id) AS package_id FROM game_deployer GROUP BY game_id HAVING COUNT(*) = 1)
               USING (package_id) WHERE d.slot = 'B' ORDER BY d.package_id"""
        )]

    def recover_game_manifest(self, game_id):
        active = self._active_source(game_id)
        return self.recover_manifests(active) if active else Result(0)

    def uninstall_game(self, game_id):
        active = self._active_source(game_id)
        return self.remove_resource(active) if active else Result(0)

    def remove_resource(self, package_id: str, slots: tuple[str, ...] = ("A", "B")) -> Result:
        self._package(package_id, "resource")
        if self._active_source(self._package_game(package_id)) != package_id:
            return Result(0)
        return self._remove(package_id, slots)

    def uninstall_core(self, *, verify=False) -> Result:
        package = self._core()
        return self._remove(package["id"], ("C",), verify_removed=verify)

    def delete_resource(self, package_id: str) -> Result:
        self._package(package_id, "resource")
        game_id = self._package_game(package_id)
        deployed = self._deployed_sources(game_id)
        if len(deployed) > 1 and package_id in deployed:
            raise ManagerError("请先整理旧版混合部署，再删除其中已部署的资源包。")
        result = self._remove(package_id, ("A", "B"), delete=True)
        self.archives.clean_pending()
        return result

    def _queue_asset_removal(self, kind: str, package_id: str) -> None:
        self.archives.queue_cleanup("payloads", package_id)
        if self.archives.receipt(package_id) is not None:
            self.archives.queue_cleanup(ARCHIVE_AREAS[kind], package_id)

    def _removal_plan(self, package_ids, slots, *, except_targets=()):
        removable = []
        protected = []
        for package_id in package_ids:
            for item in self._files(package_id):
                if item["slot"] not in slots or item["target_key"] in except_targets:
                    continue
                state, path = self._inspect(item)
                if state == "ok":
                    removable.append(item)
                elif state == "unreadable":
                    raise ManagerError(f"无法核验文件。请检查权限或关闭占用该文件的程序：{path}")
                elif state == "changed":
                    protected.append(str(path))
        return removable, protected

    def _clear_deployment(self, package_id, slots):
        for slot in slots:
            parameters = (package_id, slot)
            self.db.execute("DELETE FROM installed_file WHERE package_id = ? AND slot = ?", parameters)
            self.db.execute("DELETE FROM deployment WHERE package_id = ? AND slot = ?", parameters)

    def _remove(self, package_id: str, slots: tuple[str, ...], *, delete: bool = False,
                verify_removed: bool = False) -> Result:
        self.transactions.recover()
        removable, protected = self._removal_plan((package_id,), slots)
        if delete and protected:
            raise ManagerError("存在已变更的目标文件，资源记录已保留。请先处理该文件或单独移除所属分组。\n"
                               + "\n".join(protected[:5]))
        if verify_removed and protected:
            raise ManagerError("存在已变更的组件文件，已保留原部署记录。请先核对以下文件。\n"
                               + "\n".join(protected))
        with self.transactions.operation():
            for item in removable:
                self.transactions.remove(item)
            if verify_removed:
                for item in self._files(package_id):
                    if item["slot"] in slots:
                        path = target_path(item["root"], item["relative"])
                        if file_stat(path) is not None:
                            raise ManagerError(f"关闭核验发现目标文件仍然存在：{path}")
            with self.db:
                if delete:
                    game_id = self._package_game(package_id)
                    self._queue_asset_removal("resource", package_id)
                    self.db.execute("DELETE FROM package WHERE id = ?", (package_id,))
                    self._default_source(game_id)
                else:
                    self._clear_deployment(package_id, slots)
                self.transactions.mark_committed()
        return Result(len(removable), tuple(protected))
