"""Resolve Windows save locations from local Known Folders and Steam library data."""

import ctypes
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import islice
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from .filesystem import (
    MAX_ENTRIES, MAX_FILE_SIZE, MAX_TOTAL_SIZE, ManagerError, check_directories, file_stat, is_link,
    raw_stat, relative_path,
)
from .steam_process import RUNNING, STOPPED, UNKNOWN, _Windows, _registry_paths


FOLDERS = {
    "home": "5E6C858F-0E22-4760-9AFE-EA3317B67173",
    "windocuments": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "winsavedgames": "4C5C32FF-BB9D-43B0-B5B4-2D72E54EAAA4",
    "winappdata": "3EB685DB-65F9-4CF6-A03A-E3EF65729F3D",
    "winlocalappdata": "F1B32785-6FBA-4FCF-9D55-7B8E7F157091",
    "winlocalappdatalow": "A520A1A4-1780-4FF6-BD18-167343C5AF16",
    "winprogramdata": "62AB5D82-FDC1-4DC3-A9DD-070D1D495D97",
    "winpublic": "DFDF76A2-C82A-4D63-906A-5644AC457385",
    "windir": "F38BF404-1D43-42F2-9305-67DE0B28FC23",
}
TOKEN = re.compile(r"<([A-Za-z0-9]+)>")
VDF_TOKEN = re.compile(r'\s+|//[^\n]*|"(?:\\.|[^"\\])*"|[{}]|[^\s"{}]+')


@dataclass(frozen=True)
class SavePath:
    path: str
    kind: str
    account: str = ""
    template: str = ""
    source: str = "manual"
    key: str = ""
    pattern: str = ""


@dataclass(frozen=True)
class Discovery:
    paths: tuple[SavePath, ...]
    notes: tuple[str, ...]
    review: tuple[str, ...] = ()
    state: str = "unknown"
    files: tuple = ()
    faults: tuple[tuple[str, str], ...] = ()
    native_count: int | None = None
    unresolved_count: int | None = None
    decisions: tuple = ()


DISCOVERY_LABELS = {"unknown": "路径未知", "empty": "未发现存档", "failed": "识别失败", "unsupported": "暂不支持",
                    "review": "待确认", "found": "未备份", "partial": "部分备份成功"}


WILDCARDS = "*?["
UNTAGGED_FILE_SOURCE = "automatic-file"
MAX_SCAN = 30_000
STEAM_ID_OFFSET = 76561197960265728
IGNORED_DIRS = {"cache", "caches", "crashdumps", "logs", "screenshots", "shadercache"}
GENERIC_ROOTS = {"appdata", "local", "locallow", "roaming", "programdata", "windows", "users",
                 "documents", "saved games", "steam", "steamapps", "userdata", "common", "games",
                 "saves", "screenshots", "logs", "cache", "downloads", "desktop", "pictures", "videos"}
SETTINGS_NAMES = {"config", "configs", "configuration", "settings", "preferences", "options"}
USER_SAVE_ROOTS = {"windocuments", "winsavedgames", "winappdata", "winlocalappdata", "winlocalappdatalow"}


class UnconfirmedSaveRule(ManagerError):
    """The candidate needs manual review before it can be used."""


def pattern_parts(pattern):
    parts = pattern.split("/")
    if len(parts) > 24 or not any(mark in pattern for mark in WILDCARDS):
        raise ManagerError("存档匹配规则无效。")
    for part in parts:
        relative_path(part.replace("*", "x").replace("?", "x"))
    return tuple(parts)


def matches_scope(pattern, relative):
    """A glob can select a file or a directory containing the file."""
    parts = tuple(relative.split("/"))
    positions = {0}
    for part in pattern_parts(pattern):
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions if index < len(parts)
                         and fnmatchcase(parts[index].casefold(), part.casefold())}
    return bool(positions)


def scopes_overlap(left, right):
    first, second = Path(left.path), Path(right.path)
    if not same_tree(first, second):
        return False
    if left.pattern and right.kind == "file" and second.is_relative_to(first):
        return matches_scope(left.pattern, second.relative_to(first).as_posix())
    if right.pattern and left.kind == "file" and first.is_relative_to(second):
        return matches_scope(right.pattern, first.relative_to(second).as_posix())
    return True


def supersedes_legacy(rule, file):
    return (bool(rule.pattern) and rule.source in ("automatic", UNTAGGED_FILE_SOURCE) and file.source == "automatic"
            and file.kind == "file" and not file.pattern and rule.template == file.template
            and rule.account == file.account and scopes_overlap(rule, file))


def review_discovery(discovery):
    paths = discovery.paths
    reasons = list(discovery.review)
    return tuple(dict.fromkeys(reasons))


def discovery_state(discovery):
    if discovery.state in ("failed", "unsupported"):
        return discovery.state
    if review_discovery(discovery):
        return "review"
    return "found" if discovery.paths else discovery.state


def known_folders():
    if os.name != "nt":
        return {}
    from ctypes import wintypes

    shell = ctypes.WinDLL("shell32")
    api = shell.SHGetKnownFolderPath
    api.argtypes = (ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p))
    api.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = (ctypes.c_void_p,)
    result = {}
    for name, identifier in FOLDERS.items():
        guid = ctypes.create_string_buffer(UUID(identifier).bytes_le)
        value = ctypes.c_wchar_p()
        if api(guid, 0x4000, None, ctypes.byref(value)) == 0:  # KF_FLAG_DONT_VERIFY
            try:
                result[name] = Path(value.value)
            finally:
                free(value)
    # Some Windows profiles return the same redirected location for Local and LocalLow.
    # Preserve an independently resolved LocalLow and fall back only if it is indistinguishable.
    if result.get("home") and result.get("winlocalappdatalow") == result.get("winlocalappdata"):
        result["winlocalappdatalow"] = result["home"] / "AppData" / "LocalLow"
    return result


def read_vdf(path):
    check_directories(path.parent)
    info = file_stat(path)
    if info is None or info.st_size > 4 * 1024**2:
        return {}
    with path.open("r", encoding="utf-8-sig", errors="strict") as stream:
        source = stream.read(4 * 1024**2 + 1)
    if len(source) > 4 * 1024**2:
        return {}
    tokens = (token for token in VDF_TOKEN.findall(source) if not token.isspace() and not token.startswith("//"))
    stack = [{}]
    key = None
    for token in tokens:
        if token == "}":
            if len(stack) == 1 or key is not None:
                return {}
            stack.pop()
        elif token == "{":
            if key is None or len(stack) >= 16:
                return {}
            child = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        else:
            value = re.sub(r'\\([\\"])', r'\1', token[1:-1]) if token.startswith('"') else token
            if key is None:
                key = value.casefold()
            else:
                stack[-1][key] = value
                key = None
    return stack[0] if len(stack) == 1 and key is None else {}


def safe_directory(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path.anchor.startswith("\\\\"):
        raise ManagerError(f"请选择本地磁盘上的绝对路径：{value}")
    for part in path.parts[1:]:
        relative_path(part)
    check_directories(path)
    return path


def same_tree(left, right):
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def children(path):
    if raw_stat(path) is None:
        return []
    check_directories(path)
    entries = list(islice(path.iterdir(), MAX_SCAN + 1))
    if len(entries) > MAX_SCAN:
        raise ManagerError("存档规则匹配范围过大，请缩小路径范围。")
    return sorted(entries, key=lambda item: item.name.casefold())


class WindowsSavePaths:
    def __init__(self, *, folders=None, steam_roots=None):
        self.folders = known_folders() if folders is None else {key.casefold(): Path(value)
                                                               for key, value in folders.items()}
        if "winlocalappdatalow" not in self.folders and "winlocallow" in self.folders:
            self.folders["winlocalappdatalow"] = self.folders["winlocallow"]
        choices = ((path.parent for path in _registry_paths()) if os.name == "nt" else ()) \
            if steam_roots is None else steam_roots
        self.steam = []
        for candidate in choices:
            try:
                path = safe_directory(candidate)
                if path.is_dir() and path not in self.steam:
                    self.steam.append(path)
            except (OSError, ManagerError):
                continue

    @staticmethod
    def libraries(steam):
        roots = [steam]
        data = read_vdf(steam / "steamapps" / "libraryfolders.vdf").get("libraryfolders", {})
        if isinstance(data, dict):
            for key, item in data.items():
                value = item.get("path") if isinstance(item, dict) else item
                if key.isdecimal() and isinstance(value, str):
                    roots.append(Path(value))
        return list(dict.fromkeys(roots))

    def installed(self, appid):
        result = []
        for steam in self.steam:
            for library in self.libraries(steam):
                try:
                    root = safe_directory(library)
                    games = root / "steamapps"
                    data = read_vdf(games / f"appmanifest_{appid}.acf").get("appstate", {})
                    if (not isinstance(data, dict) or data.get("appid") != str(appid)
                            or not isinstance(data.get("installdir"), str)):
                        continue
                    name = relative_path(data["installdir"])
                    base = safe_directory(games / "common" / Path(*name.parts))
                    if base.is_dir() and (root, base) not in result:
                        result.append((root, base))
                except (OSError, ManagerError, UnicodeError):
                    continue
        return result

    def running(self, appid):
        if os.name != "nt" or not appid:
            return UNKNOWN
        try:
            import winreg

            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, fr"Software\Valve\Steam\Apps\{appid}") as key:
                    if winreg.QueryValueEx(key, "Running")[0]:
                        return RUNNING
            except FileNotFoundError:
                pass
            roots = tuple(base for _, base in self.installed(appid))
            if not roots:
                return UNKNOWN
            candidates = set()
            for root in roots:
                for folder, dirs, files in os.walk(root, followlinks=False):
                    dirs[:] = [name for name in dirs if (info := raw_stat(Path(folder) / name))
                               and not is_link(info)]
                    candidates.update(name.casefold() for name in files if name.lower().endswith(".exe"))
                    if len(candidates) > 4000:
                        return UNKNOWN
            if not candidates:
                return UNKNOWN
            return _Windows().game_state(roots, candidates)
        except (OSError, ManagerError, ValueError):
            return UNKNOWN


def split_location(location):
    parts = location.parts
    split = next((i for i, part in enumerate(parts) if any(mark in part for mark in WILDCARDS)), len(parts))
    return Path(*parts[:split]), "/".join(parts[split:])


def game_folder_key(value):
    return "".join(char for char in value.casefold() if char.isalnum())


def matched_save_entries(root):
    base = Path(root.path)
    for path in glob_existing(base, pattern_parts(root.pattern)):
        relative = path.relative_to(base)
        if any(part.casefold() in IGNORED_DIRS for part in relative.parts) or path.suffix.casefold() in {".log", ".dmp"}:
            continue
        info = raw_stat(path)
        if info is None or is_link(info):
            raise ManagerError(f"存档规则匹配了变化中的文件或链接：{path}")
        if root.source != UNTAGGED_FILE_SOURCE or stat.S_ISREG(info.st_mode):
            yield path, relative, info


def confirmed_file_scope(root):
    if root.kind == "file":
        return has_save_files(root)
    check_directories(Path(root.path))
    count = size = 0
    for _, _, info in matched_save_entries(root):
        count += 1
        size += info.st_size
        if count > MAX_ENTRIES or size > MAX_TOTAL_SIZE or info.st_size > MAX_FILE_SIZE:
            raise UnconfirmedSaveRule("用途未标记，实际匹配范围超过安全上限。")
    return count > 0


def has_save_files(root):
    base = Path(root.path)
    check_directories(base.parent)
    info = raw_stat(base)
    if info is None:
        return False
    if is_link(info):
        raise ManagerError(f"存档路径包含链接或重解析点：{base}")
    if root.kind == "file":
        if not stat.S_ISREG(info.st_mode):
            raise ManagerError(f"存档路径类型已变更：{base}")
        return True
    if not stat.S_ISDIR(info.st_mode):
        raise ManagerError(f"存档路径类型已变更：{base}")
    if root.source == UNTAGGED_FILE_SOURCE:
        return next(matched_save_entries(root), None) is not None
    candidates = glob_existing(base, pattern_parts(root.pattern)) if root.pattern else (base,)
    scanned = 0
    for match in candidates:
        if any(part.casefold() in IGNORED_DIRS for part in match.relative_to(base).parts):
            continue
        pending = [match]
        while pending:
            path = pending.pop()
            if path.name.casefold() in IGNORED_DIRS or path.suffix.casefold() in {".log", ".dmp"}:
                continue
            scanned += 1
            if scanned > MAX_SCAN:
                raise ManagerError(f"无法完成存档扫描，匹配范围过大：{base}")
            info = raw_stat(path)
            if info is None or is_link(info):
                raise ManagerError(f"存档扫描遇到变化中的路径或重解析点：{path}")
            if stat.S_ISREG(info.st_mode):
                return True
            if stat.S_ISDIR(info.st_mode):
                check_directories(path)
                pending.extend(path.iterdir())
    return False


def glob_existing(base, parts):
    pending = [(base, 0)]
    checked = 0
    while pending:
        path, step = pending.pop()
        checked += 1
        if checked > MAX_SCAN:
            raise ManagerError("存档规则匹配范围过大，请手动指定路径。")
        if step == len(parts):
            if raw_stat(path) is not None:
                yield path
            continue
        info = raw_stat(path)
        if info is None or is_link(info) or not stat.S_ISDIR(info.st_mode):
            continue
        part = parts[step]
        if not any(mark in part for mark in "*?["):
            pending.append((path / relative_path(part).name, step + 1))
            continue
        if part == "**":
            pending.append((path, step + 1))
            pending.extend((item, step) for item in reversed(children(path)))
        else:
            pending.extend((item, step + 1) for item in reversed(children(path))
                           if fnmatchcase(item.name.casefold(), part.casefold()))
