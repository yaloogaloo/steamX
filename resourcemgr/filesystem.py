from __future__ import annotations

from dataclasses import dataclass
import hashlib
import lzma
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from typing import BinaryIO
import zipfile
import zlib


class ManagerError(Exception):
    """可以直接显示给用户的操作错误。"""


class UnsafePath(ManagerError):
    pass


class MissingOrChanged(ManagerError):
    pass


CHUNK_SIZE = 1024 * 1024
MAX_ENTRIES = 10_000
MAX_FILE_SIZE = 2 * 1024**3
MAX_TOTAL_SIZE = 4 * 1024**3
INVALID_NAME = re.compile(r'[<>:"|?*\x00-\x1f]')
RESOURCE_SLOTS = {".lua": "A", ".manifest": "B"}


@dataclass(frozen=True)
class Payload:
    cache_name: str
    slot: str
    relative: str
    digest: str
    size: int


def relative_path(value: str) -> PurePosixPath:
    parts = value.split("/")
    for part in parts:
        if (
            part in ("", ".", "..")
            or part.endswith((".", " "))
            or "\\" in part
            or INVALID_NAME.search(part)
            or PureWindowsPath(part).is_reserved()
        ):
            raise UnsafePath(f"文件路径无法安全使用：{value!r}")
    return PurePosixPath(*parts)


def local_directory(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or ".." in path.parts or value.startswith(("\\\\?\\", "\\\\.\\")):
        raise UnsafePath(f"请输入普通的绝对目录路径：{value}")
    for part in path.parts[1:]:
        relative_path(part)
    check_directories(path)
    return path.resolve()


def raw_stat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def check_directories(path: Path, *, create: bool = False) -> None:
    for directory in (*reversed(path.parents), path):
        info = raw_stat(directory)
        if info is None:
            if not create:
                return
            directory.mkdir(exist_ok=True)
            info = directory.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise UnsafePath(f"目标路径含链接或非普通目录：{directory}")


def target_path(root: str, relative: str, *, create_parents: bool = False) -> Path:
    base = Path(root)
    if not base.is_absolute() or ".." in base.parts:
        raise UnsafePath(f"无效的部署目录：{root}")
    path = base.joinpath(*relative_path(relative).parts)
    check_directories(path.parent, create=create_parents)
    return path


def file_stat(path: Path) -> os.stat_result | None:
    info = raw_stat(path)
    if info is not None and (is_link(info) or not stat.S_ISREG(info.st_mode)):
        raise UnsafePath(f"目标不是普通文件：{path}")
    return info


def identity(info: os.stat_result) -> tuple[str, str]:
    if not info.st_ino:
        raise UnsafePath("目标文件系统无法提供文件标识，无法安全跟踪该文件。")
    return str(info.st_dev), str(info.st_ino)


def copy_digest(
    source: BinaryIO, destination: BinaryIO | None = None, *, limit: int | None = None
) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(CHUNK_SIZE):
        size += len(chunk)
        if limit is not None and size > limit:
            raise MissingOrChanged("文件大小与记录不符。")
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return digest.hexdigest(), size


def file_matches(path: Path, digest: str, size: int, owner: tuple[str, str]) -> bool:
    info = file_stat(path)
    if info is None or identity(info) != owner or info.st_size != size:
        return False
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            before = os.fstat(source.fileno())
            if identity(before) != owner:
                return False
            result = copy_digest(source, limit=size)
            after = os.fstat(source.fileno())
    except (FileNotFoundError, MissingOrChanged):
        return False
    latest = file_stat(path)
    return (
        latest is not None
        and identity(latest) == owner
        and before.st_mtime_ns == after.st_mtime_ns == latest.st_mtime_ns
        and result == (digest, size)
    )


def move_no_replace(source: Path, target: Path) -> None:
    if os.name == "nt":
        # Windows rename fails atomically if the target name already exists.
        source.rename(target)
    else:
        # POSIX rename can overwrite. A hard link reserves the new name first.
        os.link(source, target, follow_symlinks=False)
        source.unlink()


def unpack(archive: Path, cache: Path, *, core: bool) -> list[Payload]:
    payloads: list[Payload] = []
    entries: dict[str, tuple[str, bool]] = {}
    destinations: set[tuple[str, str]] = set()
    declared_total = 0
    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()
            if len(members) > MAX_ENTRIES:
                raise ManagerError(f"ZIP 项数超过上限（{MAX_ENTRIES:,}）。")
            for item in members:
                original = item.orig_filename.replace("\\", "/")
                is_dir = original.endswith("/")
                entry = relative_path(original.removesuffix("/") if is_dir else original)
                file_type = stat.S_IFMT(item.external_attr >> 16) if item.create_system == 3 else 0
                if file_type not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG):
                    raise UnsafePath(f"ZIP 含链接或特殊文件：{original}")
                if item.flag_bits & 1:
                    raise ManagerError(f"ZIP 含加密条目：{original}")
                declared_total += item.file_size
                if item.file_size > MAX_FILE_SIZE or declared_total > MAX_TOTAL_SIZE:
                    raise ManagerError("ZIP 超出解压限额（单文件 2 GiB，总量 4 GiB）。")

                slot = "C" if core else RESOURCE_SLOTS.get(entry.suffix.lower())
                if not core and (is_dir or slot is None):
                    # Resource extras stay in the original ZIP and never enter the cache.
                    continue

                spelling = entry.as_posix()
                key = spelling.casefold()
                previous = entries.get(key)
                if previous and (not is_dir or previous != (spelling, True)):
                    raise ManagerError(f"ZIP 内路径重复或冲突：{spelling}")
                entries[key] = (spelling, is_dir)
                for parent in entry.parents:
                    if parent == PurePosixPath("."):
                        break
                    parent_name = parent.as_posix()
                    previous = entries.setdefault(parent_name.casefold(), (parent_name, True))
                    if previous != (parent_name, True):
                        raise ManagerError(f"ZIP 内目录路径冲突：{parent_name}")

                if is_dir:
                    continue
                relative = spelling if core else entry.name
                destination = (slot, relative.casefold())
                if destination in destinations:
                    raise ManagerError(f"分发后文件重名：目录 {slot} / {relative}")
                destinations.add(destination)
                cache_name = str(len(payloads))
                with bundle.open(item) as source, (cache / cache_name).open("xb") as staged:
                    digest, size = copy_digest(source, staged, limit=item.file_size)
                    if size != item.file_size:
                        raise ManagerError(f"ZIP 文件大小校验失败：{original}")
                    staged.flush()
                    os.fsync(staged.fileno())
                payloads.append(Payload(cache_name, slot, relative, digest, size))
    except MissingOrChanged as exc:
        raise ManagerError(f"ZIP 条目的实际大小与目录记录不符：{archive.name}") from exc
    except (zipfile.BadZipFile, lzma.LZMAError, zlib.error, RuntimeError, EOFError, ValueError) as exc:
        raise ManagerError(f"无法解压 ZIP：{archive.name}。请检查压缩包是否完整及压缩方式是否受支持。") from exc
    if not payloads:
        raise ManagerError("压缩包内没有可安装的普通文件。" if core else "压缩包内找不到 .lua 或 .manifest 文件。")
    return payloads
