"""Startup routing and verified, non-destructive relocation of steamX data."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .filesystem import ManagerError, check_directories, file_stat, is_link, raw_stat, target_path
from .save_paths import safe_directory, same_tree


DATABASE = "manager.sqlite3"


def default_directory():
    if os.name == "nt":
        return Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "ResourceManager"
    return Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "resource-manager"


def startup_file():
    return default_directory().parent / "steamX" / "startup.json"


def sqlite_readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def open_library(path):
    if file_stat(path / DATABASE) is None:
        raise ManagerError(f"找不到已有数据库：{path / DATABASE}")
    try:
        with closing(sqlite_readonly(path / DATABASE)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='package'").fetchone():
                raise ManagerError(f"数据目录中的 SQLite 不是有效的 steamX 库：{path}")
    except sqlite3.Error as exc:
        raise ManagerError(f"steamX 数据库无法读取：{path / DATABASE}") from exc


@dataclass(frozen=True)
class Location:
    path: Path
    source: str


def choose_location(explicit=None, config=None, environ=None):
    config = config or startup_file()
    environ = os.environ if environ is None else environ
    if explicit is not None:
        directory = safe_directory(Path(explicit).expanduser())
        if directory.exists() and any(directory.iterdir()):
            open_library(directory)
        return Location(directory, "command")
    override = environ.get("RESOURCE_MANAGER_DATA_DIR")
    if override:
        directory = safe_directory(Path(override).expanduser())
        open_library(directory)
        return Location(directory, "environment")
    if file_stat(config):
        try:
            with config.open("r", encoding="utf-8") as stream:
                value = json.load(stream)["directory"]
            directory = safe_directory(value)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ManagerError(f"启动配置无法读取：{config}") from exc
        open_library(directory)
        return Location(directory, "configured")
    directory = safe_directory(default_directory())
    if directory.exists() and any(directory.iterdir()):
        open_library(directory)
    return Location(directory, "default")


def record_location(config, folder):
    check_directories(config.parent, create=True)
    file_stat(config)
    with NamedTemporaryFile(dir=config.parent, prefix=".startup-", delete=False) as stream:
        pending = Path(stream.name)
    try:
        with pending.open("w", encoding="utf-8") as stream:
            json.dump({"version": 1, "directory": str(folder)}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        file_stat(config)
        pending.replace(config)
    finally:
        pending.unlink(missing_ok=True)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def inventory(data):
    skip = {"manager.lock", DATABASE, DATABASE + "-wal", DATABASE + "-shm", DATABASE + "-journal"}
    files, dirs = [], []
    pending = [data]
    while pending:
        folder = pending.pop()
        check_directories(folder)
        for path in folder.iterdir():
            if folder == data and path.name in skip:
                continue
            info = path.lstat()
            if is_link(info):
                raise ManagerError(f"数据目录含链接或重解析点：{path}")
            relative = path.relative_to(data)
            if stat.S_ISDIR(info.st_mode):
                dirs.append(relative)
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                files.append((relative, info.st_size))
            else:
                raise ManagerError(f"数据目录含特殊文件：{path}")
    return files, dirs


def verify_assets(folder, db):
    for row in db.execute("""SELECT original_archive.path,original_archive.size,package.archive_digest
                             FROM original_archive JOIN package ON package.id=original_archive.package_id"""):
        file = target_path(str(folder), row[0])
        info = file_stat(file)
        if not info or (info.st_size, digest(file)) != (row[1], row[2]):
            raise ManagerError(f"原始 ZIP 缺失或摘要不符：{row[0]}")
    for package, name, expected, size in db.execute("""SELECT payload_file.package_id,cache_name,digest,size
            FROM payload_file JOIN package ON package.id=payload_file.package_id WHERE cache_ready=1"""):
        file = target_path(str(folder / "payloads"), f"{package}/{name}")
        info = file_stat(file)
        if not info or (info.st_size, digest(file)) != (size, expected):
            raise ManagerError(f"解包缓存缺失或摘要不符：{package}/{name}")
    for ref, in db.execute("SELECT DISTINCT cover_ref FROM game_steam WHERE cover_ref<>''"):
        if not file_stat(target_path(str(folder / "game-covers"), ref)):
            raise ManagerError(f"已登记的封面缓存缺失：{ref}")


def relocate(manager, destination, config):
    source = manager.data
    target = safe_directory(destination)
    if len(target.parts) < 2 or same_tree(source, target) or config.is_relative_to(target):
        raise ManagerError("请选择与当前数据目录和启动配置分离的本地目录。")
    for table, key in (("settings", "directory"), ("deployment", "root"), ("installed_file", "root"),
                       ("save_settings", "directory"), ("save_path", "path"), ("save_backup", "path")):
        for value, in manager.db.execute(f"SELECT DISTINCT {key} FROM {table} WHERE {key}<>''"):
            if same_tree(target, Path(value)):
                raise ManagerError(f"新数据目录与已登记的部署、存档或备份路径重叠：{value}")
    if target.exists() and any(target.iterdir()):
        raise ManagerError(f"目标目录已有内容，迁移不会覆盖：{target}")
    if manager.db.in_transaction or manager.db.execute("SELECT 1 FROM operation").fetchone() \
            or manager.db.execute("SELECT 1 FROM asset_cleanup").fetchone():
        raise ManagerError("尚有未收口的文件事务，请先完成恢复再迁移。")
    files, dirs = inventory(source)
    check_directories(target.parent, create=True)
    capacity = sum(size for _, size in files) + manager.db.execute("PRAGMA page_count").fetchone()[0] * \
        manager.db.execute("PRAGMA page_size").fetchone()[0] + 16 * 1024**2
    if shutil.disk_usage(target.parent).free < capacity:
        raise ManagerError("目标磁盘剩余空间不足。")
    with TemporaryDirectory(prefix=".steamx-relocate-", dir=target.parent) as work:
        stage = Path(work) / "data"
        stage.mkdir()
        with closing(sqlite3.connect(stage / DATABASE)) as output:
            manager.db.backup(output)
            if output.execute("PRAGMA integrity_check").fetchall() != [("ok",)] \
                    or output.execute("PRAGMA foreign_key_check").fetchone():
                raise ManagerError("迁移副本完整性或外键核验失败。")
        for relative in dirs:
            check_directories(stage / relative, create=True)
        fingerprints = {}
        for relative, size in files:
            original = target_path(str(source), relative.as_posix())
            copy = target_path(str(stage), relative.as_posix(), create_parents=True)
            before = file_stat(original)
            if not before or before.st_size != size:
                raise ManagerError(f"复制前已有数据发生变化：{relative}")
            shutil.copy2(original, copy)
            after = file_stat(original)
            if not after or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) \
                    or digest(original) != digest(copy):
                raise ManagerError(f"复制后的文件摘要不一致：{relative}")
            fingerprints[relative] = (after.st_dev, after.st_ino, after.st_mtime_ns)
        new_files, _ = inventory(source)
        if dict(new_files) != dict(files):
            raise ManagerError("迁移期间源目录的文件清单发生变化，请重试。")
        for relative, expected in fingerprints.items():
            current = file_stat(target_path(str(source), relative.as_posix()))
            if not current or (current.st_dev, current.st_ino, current.st_mtime_ns) != expected:
                raise ManagerError(f"迁移期间源文件发生变化：{relative}")
        with closing(sqlite_readonly(stage / DATABASE)) as output:
            verify_assets(stage, output)
            if output.execute("PRAGMA user_version").fetchone()[0] != \
                    manager.db.execute("PRAGMA user_version").fetchone()[0]:
                raise ManagerError("迁移副本的数据库版本不一致。")
        probe = type(manager)(stage)
        probe.close()
        if target.exists():
            target.rmdir()
        # Windows rename reserves a fresh destination. The target is never replaced.
        stage.rename(target)
        open_library(target)
        record_location(config, target)
    return target
