from __future__ import annotations

from contextlib import contextmanager
import errno
from pathlib import Path, PurePosixPath
import os
import sqlite3
import stat
from uuid import uuid4

from .filesystem import (
    ManagerError, MissingOrChanged, copy_digest, file_matches, file_stat,
    identity, is_link, move_no_replace, raw_stat, target_path,
)


class FileTransactions:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    @contextmanager
    def operation(self):
        self.recover()
        with self.db:
            self.db.execute("INSERT INTO operation VALUES (1, 0)")
        try:
            yield
        except Exception as original:
            try:
                self.recover()
            except (ManagerError, OSError, sqlite3.Error) as recovery:
                raise ManagerError(
                    f"操作失败：{original}\n文件回滚尚未完成：{recovery}\n"
                    "请处理占用或目录问题后重试。"
                ) from original
            raise
        try:
            self.recover()
        except (ManagerError, OSError, sqlite3.Error) as cleanup:
            raise ManagerError(f"操作已提交，但临时文件清理待完成：{cleanup}") from cleanup

    def mark_committed(self) -> None:
        # Called in the same SQLite transaction as the ownership changes.
        self.db.execute("UPDATE operation SET committed = 1 WHERE id = 1")

    def _record(self, kind, item, side: str, owner: tuple[str, str]) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO action (kind, root, relative, side, digest, size, device, inode)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (kind, item["root"], item["relative"], side, item["digest"], item["size"], *owner),
            )

    def publish(self, item, source: Path) -> tuple[str, str]:
        target = target_path(item["root"], item["relative"], create_parents=True)
        original = file_stat(target)
        if original is not None:
            if getattr(original, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY:
                # Windows can rename a read-only file but may refuse to delete its backup.
                raise PermissionError(errno.EACCES, "只读目标无法安全覆盖", str(target))
            owner = identity(original)
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(target, flags), "rb") as existing:
                before = os.fstat(existing.fileno())
                if identity(before) != owner or before.st_size != original.st_size:
                    raise MissingOrChanged(f"文件在覆盖准备期间发生变更：{target}")
                digest, size = copy_digest(existing, limit=before.st_size)
                after = os.fstat(existing.fileno())
            target_path(item["root"], item["relative"])
            current = file_stat(target)
            if (current is None or identity(current) != owner or size != before.st_size
                    or current.st_size != size
                    or not (before.st_mtime_ns == after.st_mtime_ns == current.st_mtime_ns)):
                raise MissingOrChanged(f"文件在覆盖准备期间发生变更：{target}")
            # Log the original before logging the new file. Reverse replay removes
            # the new file before restoring this exact original, including its identity.
            self._backup({**item, "digest": digest, "size": size}, target, owner)
        return self.publish_new(item, source)

    def publish_new(self, item, source: Path) -> tuple[str, str]:
        """Journal a new file. The destination is never replaced."""
        target = target_path(item["root"], item["relative"], create_parents=True)
        if raw_stat(target) is not None:
            raise FileExistsError(errno.EEXIST, "目标文件已存在", str(target))
        side = PurePosixPath(item["relative"]).with_name(f".resource-manager-{uuid4().hex}.tmp")
        temp = target_path(item["root"], side.as_posix())
        created = recorded = False
        try:
            with temp.open("xb") as staged:
                created = True
                owner = identity(temp.lstat())
                self._record("put", item, side.as_posix(), owner)
                recorded = True
                with source.open("rb") as payload:
                    result = copy_digest(payload, staged, limit=item["size"])
                if result != (item["digest"], item["size"]):
                    raise MissingOrChanged(f"资源缓存内容已变更：{source}")
                staged.flush()
                os.fsync(staged.fileno())
        except Exception:
            if created and not recorded:
                temp.unlink(missing_ok=True)
            raise
        target_path(item["root"], item["relative"])
        move_no_replace(temp, target)
        return owner

    def remove(self, item) -> None:
        target = target_path(item["root"], item["relative"])
        owner = item["device"], item["inode"]
        if not file_matches(target, item["digest"], item["size"], owner):
            raise MissingOrChanged(f"文件在操作期间发生变更：{target}")
        self._backup(item, target, owner)

    def _backup(self, item, target: Path, owner: tuple[str, str]) -> None:
        side = PurePosixPath(item["relative"]).with_name(f".resource-manager-{uuid4().hex}.tmp")
        temp = target_path(item["root"], side.as_posix())
        self._record("remove", item, side.as_posix(), owner)
        move_no_replace(target, temp)
        if not file_matches(temp, item["digest"], item["size"], owner):
            raise MissingOrChanged(f"文件在操作期间发生变更：{target}")

    def recover(self) -> None:
        operation = self.db.execute("SELECT committed FROM operation WHERE id = 1").fetchone()
        if operation is None:
            return
        committed = bool(operation["committed"])
        actions = self.db.execute("SELECT * FROM action ORDER BY id DESC").fetchall()
        for item in actions:
            self._recover_file(item, committed)
            with self.db:
                self.db.execute("DELETE FROM action WHERE id = ?", (item["id"],))
        with self.db:
            self.db.execute("DELETE FROM operation WHERE id = 1")

    @staticmethod
    def _recover_file(item, committed: bool) -> None:
        temp = target_path(item["root"], item["side"])
        owner = item["device"], item["inode"]
        temp_info = file_stat(temp)
        if temp_info is not None and identity(temp_info) != owner:
            raise ManagerError(f"临时文件已被其他文件替换：{temp}")

        if item["kind"] == "put":
            if not committed:
                target = target_path(item["root"], item["relative"])
                info = raw_stat(target)
                if info is not None and not is_link(info) and stat.S_ISREG(info.st_mode) and identity(info) == owner:
                    if not file_matches(target, item["digest"], item["size"], owner):
                        raise ManagerError(f"部署文件在回滚前已被修改：{target}")
                    target.unlink()
            if temp_info is not None:
                temp.unlink()
            return

        if temp_info is None:
            return
        if committed:
            if not file_matches(temp, item["digest"], item["size"], owner):
                raise ManagerError(f"待清理文件已被修改：{temp}")
            temp.unlink()
            return
        target = target_path(item["root"], item["relative"])
        info = file_stat(target)
        if info is None:
            move_no_replace(temp, target)
        elif identity(info) == owner:
            # POSIX may have reserved the second name before interruption.
            temp.unlink()
        else:
            raise ManagerError(f"恢复位置已被其他文件占用：{target}")
