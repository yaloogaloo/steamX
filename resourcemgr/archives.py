"""Original ZIP storage, separate from unpacked installation payloads."""

import os
from pathlib import Path
import shutil

from .filesystem import (ManagerError, MissingOrChanged, check_directories, copy_digest,
                         file_stat, relative_path, target_path)


MAX_ARCHIVE_SIZE = 5 * 1024**3
ARCHIVE_AREAS = {"resource": "resources", "core": "core"}


def archive_relative(kind: str, key: str, filename: str) -> str:
    if len(relative_path(filename).parts) != 1:
        raise ManagerError("原始 ZIP 文件名无效。")
    return f"archives/{ARCHIVE_AREAS[kind]}/{key}/{filename}"


def archive_digest(path: Path) -> tuple[str, int]:
    if file_stat(path) is None:
        raise ManagerError(f"找不到原始 ZIP：{path}")
    with path.open("rb") as source:
        return copy_digest(source, limit=MAX_ARCHIVE_SIZE)


class ArchiveStore:
    def __init__(self, data, db):
        self.data = data
        self.db = db

    def path(self, relative: str) -> Path:
        return target_path(str(self.data), relative)

    def queue_cleanup(self, area: str, key: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO asset_cleanup VALUES (?, ?)", (area, key))

    def clean_pending(self) -> None:
        for area, key in self.db.execute("SELECT area, package_id FROM asset_cleanup").fetchall():
            if len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
                raise ManagerError("资产清理记录中的资源 ID 无效。")
            branch = f"archives/{area}" if area != "payloads" else area
            directory = self.path(f"{branch}/{key}")
            try:
                check_directories(directory)
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            with self.db:
                self.db.execute("DELETE FROM asset_cleanup WHERE area = ? AND package_id = ?", (area, key))

    def copy(self, source: Path, relative: str) -> tuple[str, int]:
        if source.suffix.lower() != ".zip":
            raise ManagerError("请选择 ZIP 压缩包。")
        stored = target_path(str(self.data), relative, create_parents=True)
        try:
            with source.open("rb") as incoming, stored.open("xb") as destination:
                result = copy_digest(incoming, destination, limit=MAX_ARCHIVE_SIZE)
                destination.flush()
                os.fsync(destination.fileno())
        except MissingOrChanged as exc:
            raise ManagerError("ZIP 压缩包超过 5 GiB。") from exc
        if archive_digest(stored) != result:
            raise ManagerError("原始 ZIP 副本校验失败。")
        return result

    def receipt(self, key: str):
        return self.db.execute("SELECT path, size FROM original_archive WHERE package_id = ?", (key,)).fetchone()

    def available(self, receipt) -> bool:
        if receipt is None:
            return False
        try:
            info = file_stat(self.path(receipt["path"]))
            return info is not None and info.st_size == receipt["size"]
        except (OSError, ManagerError):
            return False
