"""Independent game-save ZIPs and non-overwriting restore transactions."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from .filesystem import (
    CHUNK_SIZE, MAX_ENTRIES, MAX_FILE_SIZE, MAX_TOTAL_SIZE, ManagerError, check_directories,
    copy_digest, file_matches, file_stat, identity, is_link, raw_stat, relative_path, target_path,
)
from .save_paths import (
    DISCOVERY_LABELS, IGNORED_DIRS, UNTAGGED_FILE_SOURCE, SavePath, discovery_state, has_save_files,
    matched_save_entries, matches_scope, pattern_parts, review_discovery, same_tree, safe_directory,
    scopes_overlap, supersedes_legacy,
)
from .save_engine import ENGINE_SOURCE
from .steam_process import RUNNING


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS save_path (
        id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES game(id) ON DELETE CASCADE,
        appid INTEGER NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('file','directory')),
        account TEXT NOT NULL, template TEXT NOT NULL, source TEXT NOT NULL, checked TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS save_backup (
        id TEXT PRIMARY KEY, game_id TEXT REFERENCES game(id) ON DELETE SET NULL,
        appid INTEGER NOT NULL, path TEXT NOT NULL UNIQUE, created TEXT NOT NULL,
        size INTEGER NOT NULL, digest TEXT NOT NULL, file_count INTEGER NOT NULL, mtime INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS save_backup_game ON save_backup(game_id, created)",
    "CREATE INDEX IF NOT EXISTS save_backup_appid ON save_backup(appid, created)",
    """CREATE TABLE IF NOT EXISTS save_batch (
        id TEXT PRIMARY KEY, game_id TEXT REFERENCES game(id) ON DELETE SET NULL,
        appid INTEGER NOT NULL, created TEXT NOT NULL, status TEXT NOT NULL, failures TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS save_batch_volume (
        backup_id TEXT PRIMARY KEY REFERENCES save_backup(id) ON DELETE CASCADE,
        batch_id TEXT NOT NULL REFERENCES save_batch(id) ON DELETE CASCADE, origin TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS save_probe (
        game_id TEXT PRIMARY KEY REFERENCES game(id) ON DELETE CASCADE,
        appid INTEGER NOT NULL, note TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS save_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), directory TEXT NOT NULL
    )""",
)
INFO = "backup-info.json"
INFO_LIMIT = 8 * 1024**2
KEY = re.compile(r"[0-9a-f]{32}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
STAGING_NAME = re.compile(r"\.save-(?:build|restore)-[a-z0-9_]{8}\Z")


class SaveConflict(ManagerError):
    def __init__(self, paths):
        super().__init__("检测到现有存档。为避免丢失游戏进度，本次自动恢复已停止，请手动处理。")
        self.paths = tuple(paths)


class SaveCancelled(ManagerError):
    pass


@dataclass(frozen=True)
class SaveBatch:
    id: str
    paths: tuple[str, ...]
    failures: tuple[str, ...]
    cancelled: bool = False

    @property
    def status(self):
        if self.failures or self.cancelled:
            return "partial" if self.paths else "cancelled" if self.cancelled else "failed"
        return "done"

    def __fspath__(self):
        if len(self.paths) != 1:
            raise TypeError("The backup batch has more than one ZIP")
        return self.paths[0]


def utc_time():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_cancel():
    return False


def check_cancel(cancel):
    if cancel():
        raise SaveCancelled("已取消，已完成的备份仍保留。")


def scope_hash(path):
    return hashlib.sha256(os.path.normcase(str(Path(path))).encode("utf-8")).hexdigest()


def path_status(root):
    p = Path(root.path)
    check_directories(p.parent)
    info = raw_stat(p)
    if info is None:
        return "missing"
    valid = stat.S_ISDIR(info.st_mode) if root.kind == "directory" else stat.S_ISREG(info.st_mode)
    if not valid or is_link(info):
        raise ManagerError(f"存档路径包含链接、重解析点或类型不符：{p}")
    return "present"


def directory_files(base, *, skip_noise, cancel=default_cancel):
    stack = [base]
    found = {}
    seen = 0
    while stack:
        check_cancel(cancel)
        folder = stack.pop()
        check_directories(folder)
        for path in folder.iterdir():
            seen += 1
            if seen > 75_000:
                raise ManagerError("存档扫描范围过大，请缩小路径范围。")
            if skip_noise and (path.name.casefold() in IGNORED_DIRS or path.suffix.casefold() in {".log", ".dmp"}):
                continue
            info = raw_stat(path)
            if not info:
                raise ManagerError(f"存档在读取过程中发生变化：{path}")
            if is_link(info):
                raise ManagerError(f"存档路径包含链接或重解析点：{path}")
            if stat.S_ISDIR(info.st_mode):
                stack.append(path)
            elif stat.S_ISREG(info.st_mode):
                relative = relative_path(path.relative_to(base).as_posix()).as_posix()
                found[relative] = info
            else:
                raise ManagerError(f"存档包含特殊文件：{path}")
    return found


def source_files(root, cancel=default_cancel):
    base = Path(root.path)
    if path_status(root) == "missing":
        return {}
    if root.kind == "file":
        return {base.name: file_stat(base)}
    if root.pattern:
        matches = {}
        for path, relative, info in matched_save_entries(root):
            check_cancel(cancel)
            if stat.S_ISDIR(info.st_mode):
                for name, file in directory_files(path, skip_noise=True, cancel=cancel).items():
                    matches[(relative / name).as_posix()] = file
            elif stat.S_ISREG(info.st_mode):
                matches[relative_path(relative.as_posix()).as_posix()] = info
            else:
                raise ManagerError(f"存档包含特殊文件：{path}")
            if len(matches) > MAX_ENTRIES:
                raise ManagerError("存档规则匹配文件超过上限。")
        return matches
    return directory_files(base, skip_noise=True, cancel=cancel)


def stamp(info):
    return identity(info), info.st_size, info.st_mtime_ns


def read_source(path, info, output, cancel):
    h = hashlib.sha256()
    size = 0
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    check_directories(path.parent)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if stamp(os.fstat(stream.fileno())) != stamp(info):
            raise ManagerError(f"游戏存档在备份期间发生变化：{path}")
        while chunk := stream.read(CHUNK_SIZE):
            check_cancel(cancel)
            size += len(chunk)
            if size > info.st_size:
                raise ManagerError(f"游戏存档在备份期间发生变化：{path}")
            h.update(chunk)
            if output is not None:
                output.write(chunk)
        current = file_stat(path)
        if current is None or not stamp(os.fstat(stream.fileno())) == stamp(current) == stamp(info) or size != info.st_size:
            raise ManagerError(f"游戏存档在备份期间发生变化：{path}")
    return h.hexdigest()


def validate_bundle(path, staging=None, cancel=default_cancel, *, offset=0):
    """Verify the ZIP's complete contents. Staging reads numeric files only."""
    check_directories(path.parent)
    if file_stat(path) is None:
        raise ManagerError(f"找不到备份文件：{path}")
    try:
        with ZipFile(path) as archive:
            members = {}
            total = 0
            for item in archive.infolist():
                name = relative_path(item.orig_filename).as_posix()
                key = name.casefold()
                mode = stat.S_IFMT(item.external_attr >> 16) if item.create_system == 3 else 0
                if key in members or mode not in (0, stat.S_IFREG) or item.flag_bits & 1 \
                        or item.external_attr & 0x400:
                    raise ManagerError(f"备份含重复、链接或危险条目：{name}")
                members[key] = item
                total += item.file_size
                if len(members) > MAX_ENTRIES + 1 or total > MAX_TOTAL_SIZE + INFO_LIMIT \
                        or item.file_size > MAX_FILE_SIZE:
                    raise ManagerError("备份超出文件数或解压大小限制。")
            manifest = members.pop(INFO, None)
            if not manifest or manifest.file_size > INFO_LIMIT:
                raise ManagerError("备份清单缺失或过大。")
            data = json.loads(archive.read(manifest))
            if not isinstance(data, dict) or data.get("format") not in (1, 2) or type(data.get("appid")) is not int \
                    or not 0 <= data["appid"] < 2**32 or not KEY.fullmatch(data.get("id", "")):
                raise ManagerError("无法识别备份格式或游戏身份。")
            modern = data["format"] == 2
            if modern and (not KEY.fullmatch(data.get("batch", "")) or len(data["roots"]) != 1):
                raise ManagerError("备份批次或原始目录清单无效。")
            roots = {}
            for root in data["roots"]:
                key = root["key"]
                if not KEY.fullmatch(key) or key in roots or root["kind"] not in ("file", "directory") \
                        or not isinstance(root["account"], str) or not DIGEST.fullmatch(root["scope"]):
                    raise ManagerError("备份存档根目录映射无效。")
                if modern:
                    origin = Path(root["origin"])
                    if (not origin.is_absolute() or ".." in origin.parts or len(origin.parts) < 3
                            or scope_hash(origin) != root["scope"]):
                        raise ManagerError("备份原始位置清单无效。")
                if root.get("pattern"):
                    if root["kind"] != "directory":
                        raise ManagerError("备份存档匹配规则与目录类型不符。")
                    pattern_parts(root["pattern"])
                roots[key] = root
            files = data["files"]
            if not isinstance(files, list) or not files or len(files) != len(members):
                raise ManagerError("备份文件与清单数量不同。")
            used = set()
            for number, entry in enumerate(files):
                check_cancel(cancel)
                key = entry["root"]
                rel = relative_path(entry["relative"]).as_posix()
                if key not in roots or (roots[key]["kind"] == "file" and "/" in rel):
                    raise ManagerError("备份中的相对路径与逻辑目录不符。")
                if roots[key].get("pattern") and not matches_scope(roots[key]["pattern"], rel):
                    raise ManagerError("备份文件不符合清单中的匹配规则。")
                name = f"files/{key}/{rel}"
                item = members.pop(name.casefold(), None)
                if not item or item.orig_filename != name or type(entry["size"]) is not int \
                        or entry["size"] != item.file_size or not DIGEST.fullmatch(entry["sha256"]):
                    raise ManagerError("备份文件与清单不符。")
                used.add(key)
                with archive.open(item) as source:
                    if staging is None:
                        result = copy_digest(source, limit=item.file_size)
                    else:
                        with (staging / str(offset + number)).open("xb") as output:
                            result = copy_digest(source, output, limit=item.file_size)
                if result != (entry["sha256"], entry["size"]):
                    raise ManagerError("备份文件 SHA-256 核验失败。")
            if members or used != set(roots):
                raise ManagerError("备份清单存在未登记文件或空逻辑根。")
            return data
    except (BadZipFile, KeyError, ValueError, TypeError, RuntimeError, EOFError, NotImplementedError) as exc:
        raise ManagerError("备份 ZIP 损坏或清单无效。") from exc


class SaveStore:
    def __init__(self, data, db, transactions):
        self.data, self.db, self.transactions = Path(data), db, transactions

    def clean_staging(self):
        with self.db:
            self.db.execute("""UPDATE save_batch SET status='interrupted',
                failures=? WHERE status='running'""", (json.dumps(["上次备份中断，已提交的 ZIP 仍可单独恢复。"]),))
        for directory in self.data.iterdir():
            if not STAGING_NAME.fullmatch(directory.name):
                continue
            try:
                info = raw_stat(directory)
                if not info or is_link(info) or not stat.S_ISDIR(info.st_mode):
                    continue
                files = list(directory.iterdir())
                if all(file.name.isdecimal() or file.name in ("snapshot.zip", "info") or
                       (file.suffix == ".zip" and KEY.fullmatch(file.stem)) for file in files) \
                        and all(file_stat(file) for file in files):
                    for file in files:
                        file.unlink()
                    directory.rmdir()
            except (ManagerError, OSError):
                continue

    def game(self, game_id):
        row = self.db.execute("""SELECT game.name, COALESCE(game_steam.appid,0) appid FROM game
            LEFT JOIN game_steam ON game_steam.game_id=game.id WHERE game.id=?""", (game_id,)).fetchone()
        if row is None:
            raise ManagerError("游戏记录已不存在。")
        return row["name"], row["appid"]

    def root(self):
        row = self.db.execute("SELECT directory FROM save_settings WHERE id=1").fetchone()
        return row[0] if row else ""

    def set_root(self, value):
        folder = safe_directory(value)
        if len(folder.parts) < 2 or same_tree(folder, self.data):
            raise ManagerError("备份目录须独立于软件数据目录，且不能是磁盘根目录。")
        for row in self.db.execute("SELECT path FROM save_path"):
            if same_tree(folder, Path(row[0])):
                raise ManagerError("备份目录与已配置的存档路径重叠。")
        check_directories(folder, create=True)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO save_settings VALUES (1, ?)", (str(folder),))

    def paths(self, game_id):
        _, appid = self.game(game_id)
        return [SavePath(row["path"], row["kind"], row["account"], row["template"], row["source"], row["id"],
                         row["pattern"])
                for row in self.db.execute("SELECT * FROM save_path WHERE game_id=? AND appid=? ORDER BY rowid",
                                           (game_id, appid))]

    def backup_paths(self, game_id):
        paths = [root for root in self.paths(game_id) if root.source != "history"]
        manual = [root for root in paths if root.source == "manual"]
        if manual:
            return manual
        patterns = [root for root in paths if root.pattern]
        return [root for root in paths if not any(supersedes_legacy(rule, root) for rule in patterns)]

    def needs_discovery(self, game_id):
        paths = self.backup_paths(game_id)
        return not any(root.source == "manual" for root in paths)

    def add_path(self, game_id, root, *, replace_key=None):
        with self.db:
            return self._add_path(game_id, root, replace_key=replace_key)

    def _add_path(self, game_id, root, *, replace_key=None):
        _, appid = self.game(game_id)
        path = Path(root.path)
        if root.kind not in ("file", "directory"):
            raise ManagerError("请选择文件或目录类型。")
        if root.pattern:
            if root.kind != "directory":
                raise ManagerError("只有目录可以保存文件匹配规则。")
            pattern_parts(root.pattern)
        path = safe_directory(path) if root.kind == "directory" else safe_directory(path.parent) / relative_path(path.name).name
        if len(path.parts) < 3 or same_tree(path, self.data) or self.root() and same_tree(path, Path(self.root())):
            raise ManagerError(f"请选择独立的游戏存档路径：{path}")
        for backup, in self.db.execute("SELECT path FROM save_backup"):
            if same_tree(path, Path(backup).parent):
                raise ManagerError(f"存档路径与历史备份目录重叠：{path}")
        previous = self.paths(game_id)
        root = replace(root, path=str(path), key=replace_key or uuid4().hex)
        if any(item.source != "history" and item.key != replace_key and
               (Path(item.path), item.kind, item.pattern) == (path, root.kind, root.pattern)
               for item in previous):
            raise ManagerError(f"这个存档路径已配置：{path}")
        if replace_key and not any(item.key == replace_key for item in previous):
            raise ManagerError("存档路径配置已变更，请刷新。")
        path_status(root)
        self.db.execute("""INSERT INTO save_path
                (id, game_id, appid, path, kind, account, template, source, checked, pattern)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET path=excluded.path,kind=excluded.kind,account=excluded.account,
                    template=excluded.template,source=excluded.source,checked=excluded.checked,pattern=excluded.pattern""",
            (root.key, game_id, appid, root.path, root.kind, root.account, root.template, root.source,
             utc_time(), root.pattern))
        return root

    def remove_path(self, game_id, key):
        with self.db:
            self.db.execute("DELETE FROM save_path WHERE game_id=? AND id=?", (game_id, key))

    def remember_probe(self, game_id, note, state):
        _, appid = self.game(game_id)
        with self.db:
            value = json.dumps({"state": state, "detail": note}, ensure_ascii=False)
            self.db.execute("INSERT OR REPLACE INTO save_probe VALUES (?,?,?)", (game_id, appid, value))

    def apply_discovery(self, game_id, appid, discovery, paths=()):
        if self.game(game_id)[1] != appid:
            raise ManagerError("Steam AppID 已改变，请重新识别。")
        current = self.backup_paths(game_id)
        paths = tuple(paths)
        details = list(dict.fromkeys((*discovery.notes, *review_discovery(discovery))))
        state = "found" if paths else discovery_state(discovery)
        if not paths:
            self.remember_probe(game_id, "\n".join(details), state)
            return
        if discovery.files:
            if not any(root.source == "manual" for root in current):
                self._replace_engine_paths(game_id, paths)
            self.remember_probe(game_id, "\n".join(details), state)
            return
        # Historical root keys still identify the exact destination of an older backup.
        # Archive only stale automatic mappings after an applicable path was selected.
        stale = [root for root in current if root.source in ("automatic", UNTAGGED_FILE_SOURCE)
                 and not has_save_files(root)
                 and not any((Path(root.path), root.pattern) == (Path(item.path), item.pattern) for item in paths)]
        eligible = [item for item in paths if not any(
            scopes_overlap(item, old) and old.source != 'history' and old not in stale and not supersedes_legacy(item, old) for old in current
        )]
        with self.db:
            if eligible:
                self.db.executemany("UPDATE save_path SET source='history' WHERE game_id=? AND id=?",
                                    ((game_id, root.key) for root in stale))
            for item in eligible:
                if not any(scopes_overlap(item, old) and old.source != "history"
                           and not supersedes_legacy(item, old) for old in self.paths(game_id)):
                    self._add_path(game_id, item)
        self.remember_probe(game_id, "\n".join(details), state)

    def _replace_engine_paths(self, game_id, paths):
        current = {Path(root.path): root for root in self.backup_paths(game_id)
                   if root.source == ENGINE_SOURCE}
        keep = {Path(root.path) for root in paths}
        retire = [(root.key,) for root in self.backup_paths(game_id)
                  if root.source != ENGINE_SOURCE or Path(root.path) not in keep]
        with self.db:
            self.db.executemany("UPDATE save_path SET source='history' WHERE id=?", retire)
            for root in paths:
                if Path(root.path) not in current:
                    self._add_path(game_id, root)


    def backups(self, game_id):
        _, appid = self.game(game_id)
        return [dict(row, available=self.available(row)) for row in self.db.execute(
            """SELECT b.*, v.batch_id, v.origin, s.status AS batch_status FROM save_backup b
               LEFT JOIN save_batch_volume v ON v.backup_id=b.id LEFT JOIN save_batch s ON s.id=v.batch_id
               WHERE b.game_id=? OR (b.appid=? AND b.appid<>0) ORDER BY b.created DESC,b.rowid DESC""", (game_id, appid))]

    @staticmethod
    def available(row):
        try:
            path = Path(row["path"])
            check_directories(path.parent)
            info = file_stat(path)
            return bool(info and (info.st_size, info.st_mtime_ns) == (row["size"], row["mtime"]))
        except (ManagerError, OSError):
            return False

    def presentation(self, game_id):
        paths = self.backup_paths(game_id)
        backups = [row for row in self.backups(game_id) if row["available"]]
        _, appid = self.game(game_id)
        probe = self.db.execute("SELECT note FROM save_probe WHERE game_id=? AND appid=?", (game_id, appid)).fetchone()
        state, details = "unknown", ""
        if probe and probe[0]:
            details = probe[0]
            try:
                record = json.loads(details)
                if isinstance(record, dict) and record.get("state") in DISCOVERY_LABELS:
                    state, details = record["state"], record.get("detail", "")
            except ValueError:
                pass  # Legacy free text is not evidence that a scan succeeded.
        notes = [details] if details else []
        if backups:
            notes.insert(0, f"{len(backups)} 份已核验备份 · 最近 {backups[0]['created']}")
        label = DISCOVERY_LABELS[state]
        if backups and state not in {"failed", "review", "partial"}:
            label = "已备份"
        if paths:
            notes.extend(f"{item.path}{' / ' + item.pattern if item.pattern else ''}" for item in paths)
            if state == "partial" or any(item.source == ENGINE_SOURCE for item in paths):
                return label, "\n".join(notes)
            try:
                missing = [item.path for item in paths if path_status(item) == "missing"]
                present = not missing and any([has_save_files(item) for item in paths])
            except (OSError, ManagerError) as exc:
                return "识别失败", "\n".join([*notes, str(exc)])
            if missing:
                label = "路径失效"
                notes.extend(missing)
            elif present:
                label = "已备份" if backups else "未备份"
            elif state not in {"failed", "review"}:
                label = "未发现存档"
        return label, "\n".join(notes)

    @staticmethod
    def engine_members(roots, discovery):
        if discovery is None or discovery.state != "found" or not discovery.files:
            detail = " / ".join((*discovery.review, *discovery.notes)) if discovery else "缺少 Ludusavi 文件清单。"
            raise ManagerError(detail)
        members = {root.key: {} for root in roots}
        for entry in discovery.files:
            path = Path(entry.path)
            matches = [root for root in roots if path.is_relative_to(root.path)]
            if matches:
                root = max(matches, key=lambda value: len(Path(value.path).parts))
                relative = relative_path(path.relative_to(root.path).as_posix()).as_posix()
                members[root.key][relative] = entry.size
        return members

    @staticmethod
    def _source_path(root, relative):
        return Path(root.path) if root.kind == "file" else target_path(root.path, relative)

    def _scan_volume(self, root, members, cancel):
        if members is None:
            return source_files(root, cancel)
        result = {}
        for relative, size in members.items():
            check_cancel(cancel)
            path = self._source_path(root, relative)
            info = file_stat(path)
            if info is None or info.st_size != size:
                raise ManagerError(f"存档在扫描后变化或无法读取：{path}")
            result[relative] = info
        return result

    def backup(self, game_id, running, *, cancel=default_cancel, discovery=None, rescan=None):
        name, appid = self.game(game_id)
        roots = list({(Path(root.path), root.kind, root.pattern): root
                      for root in self.backup_paths(game_id)}.values())
        if not roots:
            raise ManagerError("存档路径未知，请先识别或手动配置。")
        if not self.root():
            raise ManagerError("请在设置中选择存档备份目录。")
        base = safe_directory(self.root())
        if running(appid) == RUNNING:
            raise ManagerError("检测到游戏正在运行，请退出游戏后备份。")
        automatic = all(root.source == ENGINE_SOURCE for root in roots)
        if automatic and rescan is None:
            raise ManagerError("本次备份缺少 Ludusavi 复核。")
        members = self.engine_members(roots, discovery) if automatic else {}
        initial_hashes = {Path(item.path): item.sha256 for item in discovery.files} if automatic else {}
        batch, created = uuid4().hex, utc_time()
        paths, failures = [], []
        faults = dict(discovery.faults) if automatic else {}
        failures.extend(f"{path} · {issue}" for path, issue in faults.items())
        if automatic:
            failures.extend(discovery.review)
        cancelled = False
        with self.db:
            self.db.execute("INSERT INTO save_batch VALUES (?,?,?,?,?,?)",
                            (batch, game_id, appid, created, "running", "[]"))
        try:
            with TemporaryDirectory(prefix=".save-build-", dir=self.data) as temporary:
                directory = Path(temporary)
                staged = []
                seen = set()
                # A wider successfully scanned root owns overlaps. A failed root never claims files.
                for root in sorted(roots, key=lambda item: (len(Path(item.path).parts), item.kind == "file")):
                    check_cancel(cancel)
                    try:
                        if same_tree(base, Path(root.path)):
                            raise ManagerError("备份目录与存档源路径重叠。")
                        if path_status(root) != "present":
                            raise ManagerError("存档路径失效。")
                        if any(same_tree(Path(root.path), Path(path)) for path in faults):
                            continue
                        scanned = self._scan_volume(root, members.get(root.key), cancel)
                        files = {rel: info for rel, info in scanned.items() if
                                 self._source_path(root, rel) not in seen}
                        if not scanned:
                            failures.append(f"{root.path} · 未发现实际存档。")
                        if not files:
                            continue
                        key = uuid4().hex
                        archive = directory / f"{key}.zip"
                        records = self._stage_volume(archive, root, files, key, batch, created, appid, name, cancel)
                        if automatic and any(initial_hashes.get(self._source_path(root, record["relative"])) not in
                                             ("", record["sha256"]) for record in records):
                            raise ManagerError("文件在初扫与归档之间发生变化。")
                        staged.append((archive, key, root, scanned, files, records))
                        seen.update(self._source_path(root, relative) for relative in files)
                    except SaveCancelled:
                        raise
                    except (ManagerError, OSError) as exc:
                        failures.append(f"{root.path} · {exc}")

                fresh = None
                if automatic and staged:
                    observed = rescan()
                    fresh = self.engine_members(roots, observed)
                    faults.update(observed.faults)
                    before = {Path(item.path): item for item in discovery.files}
                    after_files = {Path(item.path): item for item in observed.files}
                    old_decisions = {Path(item.physical_path): item for item in discovery.decisions}
                    for item in observed.decisions:
                        path = Path(item.physical_path)
                        if item.status != "EXCLUDED" and old_decisions.get(path) != item:
                            faults[str(path.parent)] = "发布前文件范围或用途发生变化。"
                    for path, item in before.items():
                        if after_files.get(path) != item:
                            faults[str(path.parent)] = "发布前文件身份或内容发生变化。"
                    failures.extend(f"{path} · {issue}" for path, issue in faults.items())
                    failures.extend(observed.review)
                    known = {Path(root.path) for root in roots}
                    for path in observed.paths:
                        if not any(Path(path.path).is_relative_to(prior) for prior in known):
                            failures.append(f"{path.path} · 备份期间出现新的存档目录，请重试。")
                for archive, key, root, scanned, files, records in staged:
                    check_cancel(cancel)
                    try:
                        if any(same_tree(Path(root.path), Path(path)) for path in faults):
                            raise ManagerError("目录复核发现不可读文件。")
                        after = self._scan_volume(root, fresh.get(root.key) if fresh is not None else None, cancel)
                        if {rel: stamp(info) for rel, info in after.items()} != {
                            rel: stamp(info) for rel, info in scanned.items()
                        }:
                            raise ManagerError("备份期间存档文件集合发生变化。")
                        for record in records:
                            rel = record["relative"]
                            if read_source(self._source_path(root, rel), files[rel], None, cancel) != record["sha256"]:
                                raise ManagerError(f"备份期间存档内容发生变化：{rel}")
                        if running(appid) == RUNNING:
                            raise ManagerError("游戏在备份期间启动。")
                        paths.append(self._publish_volume(archive, root, key, batch, created, game_id, appid,
                                                          base, len(records), cancel))
                    except SaveCancelled:
                        raise
                    except (ManagerError, OSError, sqlite3.Error) as exc:
                        failures.append(f"{root.path} · {exc}")
        except SaveCancelled:
            cancelled = True
            failures.append("备份已取消，已提交的 ZIP 保留。")
        except (ManagerError, OSError, sqlite3.Error) as exc:
            failures.append(str(exc))
        if not paths and not failures:
            failures.append("未发现实际存档，没有创建 ZIP。")
        result = SaveBatch(batch, tuple(paths), tuple(dict.fromkeys(failures)), cancelled)
        with self.db:
            self.db.execute("UPDATE save_batch SET status=?, failures=? WHERE id=?",
                            (result.status, json.dumps(result.failures, ensure_ascii=False), batch))
        if result.status == "partial":
            self.remember_probe(game_id, "\n".join(result.failures), "partial")
        elif result.status == "done":
            self.remember_probe(game_id, "", "found")
        if not paths:
            if cancelled:
                raise SaveCancelled(result.failures[0])
            raise ManagerError("\n".join(result.failures))
        return result

    def _stage_volume(self, archive, root, files, key, batch, created, appid, name, cancel):
        sizes = [info.st_size for info in files.values()]
        if len(sizes) > MAX_ENTRIES or max(sizes) > MAX_FILE_SIZE or sum(sizes) > MAX_TOTAL_SIZE:
            raise ManagerError("该目录超出存档文件数或容量上限。")
        records = []
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=3) as output:
            for relative, info in sorted(files.items()):
                with output.open(f"files/{root.key}/{relative}", "w", force_zip64=True) as member:
                    digest = read_source(self._source_path(root, relative), info, member, cancel)
                records.append({"root": root.key, "relative": relative, "size": info.st_size, "sha256": digest})
            logical = {"key": root.key, "kind": root.kind, "account": root.account, "scope": scope_hash(root.path),
                       "origin": root.path, "label": Path(root.path).name, "pattern": root.pattern}
            output.writestr(INFO, json.dumps({"format": 2, "id": key, "batch": batch, "appid": appid,
                            "name": name, "created": created, "roots": [logical], "files": records}, ensure_ascii=False))
        validate_bundle(archive, cancel=cancel)
        return records

    def _publish_volume(self, archive, root, key, batch, created, game_id, appid, base, count, cancel):
        folder = str(appid) if appid else f"local-{game_id}"
        filename = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{key[:12]}.zip"
        relative = f"{folder}/{filename}"
        output = target_path(str(base), relative, create_parents=True)
        with archive.open("rb") as stream:
            digest, size = copy_digest(stream)
        check_cancel(cancel)
        item = {"root": str(base), "relative": relative, "digest": digest, "size": size}
        with self.transactions.operation():
            owner = self.transactions.publish_new(item, archive)
            if not file_matches(output, digest, size, owner):
                raise ManagerError("备份发布后无法通过完整性校验。")
            with self.db:
                self.db.execute("INSERT INTO save_backup VALUES (?,?,?,?,?,?,?,?,?)", (
                    key, game_id, appid, str(output), created, size, digest, count, output.stat().st_mtime_ns,
                ))
                self.db.execute("INSERT INTO save_batch_volume VALUES (?,?,?)", (key, batch, root.path))
                self.transactions.mark_committed()
        return str(output)

    def _backup_row(self, game_id, key):
        row = next((item for item in self.backups(game_id) if item["id"] == key), None)
        if not row:
            raise ManagerError("找不到该历史备份记录。")
        return row

    def import_history(self, game_id, archive, bundle, digest, size):
        _, appid = self.game(game_id)
        if appid != bundle["appid"]:
            raise ManagerError("下载的备份不属于此游戏。")
        key = bundle["id"]
        previous = self.db.execute("SELECT * FROM save_backup WHERE id=?", (key,)).fetchone()
        if previous:
            if (previous["digest"], previous["size"], previous["appid"]) != (digest, size, appid):
                raise ManagerError("历史备份 ID 已用于另一份文件。")
            if self.available(previous):
                if previous["game_id"] is None:
                    with self.db:
                        self.db.execute("UPDATE save_backup SET game_id=? WHERE id=?", (game_id, key))
                return
        base = self.root()
        relative = f"{appid or 'local-' + game_id}/drive-{key}-{digest[:12]}.zip"
        output = target_path(str(base), relative)
        if raw_stat(output) is not None:
            raise ManagerError("本地备份目录已存在同名文件，请另存下载文件。")
        created = bundle.get("created") or datetime.now(timezone.utc).isoformat()
        if not isinstance(created, str) or len(created) > 64:
            raise ManagerError("备份时间字段无效。")
        item = {"root": str(base), "relative": relative, "digest": digest, "size": size}
        with self.transactions.operation():
            owner = self.transactions.publish_new(item, archive)
            if not file_matches(output, digest, size, owner):
                raise ManagerError("下载备份发布后完整性核验失败。")
            with self.db:
                if previous:
                    self.db.execute("UPDATE save_backup SET game_id=?,path=?,mtime=? WHERE id=?",
                                    (game_id, str(output), output.stat().st_mtime_ns, key))
                else:
                    self.db.execute("INSERT INTO save_backup VALUES (?,?,?,?,?,?,?,?,?)", (
                        key, game_id, appid, str(output), created, size, digest, len(bundle["files"]),
                        output.stat().st_mtime_ns,
                    ))
                if bundle["format"] == 2:
                    batch = bundle["batch"]
                    self.db.execute("INSERT OR IGNORE INTO save_batch VALUES (?,?,?,?,?,?)",
                                    (batch, game_id, appid, created, "imported", "[]"))
                    existing = self.db.execute("SELECT appid FROM save_batch WHERE id=?", (batch,)).fetchone()
                    if existing[0] != appid:
                        raise ManagerError("下载的备份批次属于其他游戏。")
                    self.db.execute("INSERT OR REPLACE INTO save_batch_volume VALUES (?,?,?)",
                                    (key, batch, bundle["roots"][0]["origin"]))
                self.transactions.mark_committed()

    @staticmethod
    def _check_archive(row):
        path = Path(row["path"])
        check_directories(path.parent)
        info = file_stat(path)
        if not info or not file_matches(path, row["digest"], row["size"], identity(info)):
            raise ManagerError("历史备份缺失或已变更，无法自动恢复。")
        return path

    def delete_backup(self, game_id, key):
        row = self._backup_row(game_id, key)
        file = self._check_archive(row)
        device, inode = identity(file_stat(file))
        item = dict(row, root=str(file.parent), relative=file.name, device=device, inode=inode)
        with self.transactions.operation():
            self.transactions.remove(item)
            with self.db:
                self.db.execute("DELETE FROM save_backup WHERE id=?", (key,))
                self.transactions.mark_committed()

    def restore(self, game_id, key, running, *, export=None, target=None):
        keys = (key,) if isinstance(key, str) else tuple(dict.fromkeys(key))
        if not keys or (export is not None or target is not None) and len(keys) != 1:
            raise ManagerError("指定目录或解压时请选择一份 ZIP。")
        if export is not None and target is not None:
            raise ManagerError("请选择恢复或独立解压。")
        _, appid = self.game(game_id)
        configured = {root.key: root for root in self.paths(game_id)}
        rows = {row["id"]: row for row in self.backups(game_id)}
        if any(key not in rows for key in keys):
            raise ManagerError("找不到该历史备份记录。")
        with TemporaryDirectory(prefix=".save-restore-", dir=self.data) as temporary:
            staged = Path(temporary)
            plan, targets, used = [], [], set()
            total = 0
            for key in keys:
                row = rows[key]
                archive = self._check_archive(row)
                bundle = validate_bundle(archive, staged, offset=total)
                if bundle["id"] != key or bundle["appid"] != row["appid"]:
                    raise ManagerError("备份清单与记录不符。")
                if bundle["format"] == 2 and (bundle["batch"] != row["batch_id"]
                                              or bundle["roots"][0]["origin"] != row["origin"]):
                    raise ManagerError("备份原始目录与登记记录不符。")
                volume = {}
                if export is not None:
                    base = self._restore_directory(export, rows.values())
                    if any(same_tree(base, Path(root.path)) for root in configured.values()):
                        raise ManagerError("请选择与现有存档分开的目录。")
                    if base.exists() and any(base.iterdir()):
                        raise ManagerError("请选择空目录，避免混入已有文件。")
                else:
                    if bundle["appid"] != appid:
                        raise ManagerError("备份 Steam AppID 与当前游戏不符。可解压到独立目录。")
                    if target is not None and len(bundle["roots"]) != 1:
                        raise ManagerError("此历史 ZIP 包含多个原始目录，请恢复到原路径或独立解压。")
                    for info in bundle["roots"]:
                        if bundle["format"] == 2:
                            origin = Path(info["origin"])
                        else:
                            prior = configured.get(info["key"])
                            origin = (Path(prior.path) if prior and
                                      (prior.kind, scope_hash(prior.path), prior.pattern) ==
                                      (info["kind"], info["scope"], info.get("pattern", "")) else None)
                        if target is not None:
                            base = self._restore_directory(target, rows.values())
                            if info["kind"] == "file":
                                filename = next(record["relative"] for record in bundle["files"]
                                                if record["root"] == info["key"])
                                base = base / relative_path(filename).name
                            origin = base
                        if origin is None:
                            raise ManagerError("历史 ZIP 的原始路径映射缺失，请明确指定恢复目录。")
                        checked = self._restore_directory(origin if info["kind"] == "directory" else origin.parent,
                                                          rows.values())
                        restored_path = checked if info["kind"] == "directory" else checked / relative_path(origin.name).name
                        root = SavePath(str(restored_path), info["kind"], key=info["key"], pattern=info.get("pattern", ""))
                        volume[root.key] = root
                        targets.append(root)
                for index, record in enumerate(bundle["files"], start=total):
                    rel = record["relative"]
                    if export is not None:
                        directory, relative = base, f"files/{record['root']}/{rel}"
                    else:
                        root = volume[record["root"]]
                        current = Path(root.path)
                        directory, relative = (current.parent, current.name) if root.kind == "file" else (current, rel)
                    destination = target_path(str(directory), relative)
                    if destination in used or raw_stat(destination) is not None:
                        raise SaveConflict((destination,))
                    used.add(destination)
                    item = {"root": str(directory), "relative": relative, "digest": record["sha256"], "size": record["size"]}
                    plan.append((item, staged / str(index), destination))
                total += len(bundle["files"])
                if export is not None:
                    info = staged / "info"
                    info.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
                    with info.open("rb") as stream:
                        digest, size = copy_digest(stream)
                    plan.append(({"root": str(base), "relative": INFO, "digest": digest, "size": size}, info, base / INFO))
            if export is None:
                self._check_not_running(running(appid))
                self._conflicts(targets, set())
            restored = set()
            try:
                with self.transactions.operation():
                    for item, source, destination in plan:
                        owner = self.transactions.publish_new(item, source)
                        if not file_matches(destination, item["digest"], item["size"], owner):
                            raise ManagerError(f"恢复后的文件无法核验：{destination}")
                        restored.add(destination)
                    if export is None:
                        self._check_not_running(running(appid))
                        self._conflicts(targets, restored)
                    with self.db:
                        self.transactions.mark_committed()
            except FileExistsError as exc:
                raise SaveConflict((Path(exc.filename or plan[0][2]),)) from exc
        return total

    def _restore_directory(self, value, archives):
        folder = safe_directory(value)
        if (len(folder.parts) < 3 or same_tree(folder, self.data)
                or self.root() and same_tree(folder, Path(self.root()))
                or any(same_tree(folder, Path(row["path"]).parent) for row in archives)):
            raise ManagerError("恢复目标必须独立于软件数据和备份目录。")
        return folder

    @staticmethod
    def _conflicts(roots, allowed):
        conflicts = []
        for root in roots:
            base = Path(root.path)
            if path_status(root) == "missing":
                continue
            actual = {base} if root.kind == "file" else {base / Path(relative) for relative in source_files(root)}
            conflicts.extend(actual - allowed)
        if conflicts:
            raise SaveConflict(conflicts)

    @staticmethod
    def _check_not_running(state):
        if state == RUNNING:
            raise ManagerError("检测到游戏正在运行，请先退出游戏。")


def backup_batch(store, game_ids, running, cancel=default_cancel, progress=lambda *_: None):
    ids = tuple(dict.fromkeys(game_ids))
    outcomes = []
    for game_id in ids:
        if cancel():
            state, value = "cancelled", "已取消"
        else:
            try:
                value = store.backup(game_id, running, cancel=cancel)
                state = value.status
            except SaveCancelled as exc:
                state, value = "cancelled", str(exc)
            except (OSError, ManagerError, sqlite3.Error) as exc:
                state, value = "failed", str(exc)
        outcomes.append((game_id, state, value))
        progress(len(outcomes), len(ids), game_id, state, value)
    return outcomes
