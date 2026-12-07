"""Read and coordinate the Steam client in the current Windows session."""

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep

from .filesystem import ManagerError, file_stat, identity, target_path


RUNNING, STOPPED, UNKNOWN = "运行中", "未运行", "无法确认"
EXITING, STARTING = "正在退出", "正在启动"
EXIT_TIMEOUT = 30
FILE_TIMEOUT = 8
START_TIMEOUT = 20
INVALID_HANDLE = ctypes.c_void_p(-1).value


@dataclass(frozen=True)
class SteamState:
    status: str
    executable: Path | None = None
    file_id: tuple[str, str] | None = None
    pids: tuple[int, ...] = ()
    detail: str = ""


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


class _Windows:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        dword, handle = wintypes.DWORD, wintypes.HANDLE
        entry = ctypes.POINTER(_ProcessEntry)
        dword_pointer = ctypes.POINTER(dword)
        signatures = {
            "CreateToolhelp32Snapshot": (handle, [dword, dword]),
            "Process32FirstW": (wintypes.BOOL, [handle, entry]),
            "Process32NextW": (wintypes.BOOL, [handle, entry]),
            "ProcessIdToSessionId": (wintypes.BOOL, [dword, dword_pointer]),
            "OpenProcess": (handle, [dword, wintypes.BOOL, dword]),
            "QueryFullProcessImageNameW": (wintypes.BOOL, [handle, dword, wintypes.LPWSTR, dword_pointer]),
            "CreateFileW": (handle, [wintypes.LPCWSTR, dword, dword, ctypes.c_void_p, dword, dword, handle]),
            "CloseHandle": (wintypes.BOOL, [handle]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(self.kernel, name)
            function.restype, function.argtypes = result, args
        self.session = self._session_of(os.getpid())

    def _session_of(self, pid):
        result = wintypes.DWORD()
        if not self.kernel.ProcessIdToSessionId(pid, ctypes.byref(result)):
            if ctypes.get_last_error() == 87:  # Process exited after the snapshot.
                return None
            raise ctypes.WinError(ctypes.get_last_error())
        return result.value

    def _image(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            if ctypes.get_last_error() == 87:
                return None
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            name = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(name))
            if not self.kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(length)):
                if ctypes.get_last_error() == 87:
                    return None
                raise ctypes.WinError(ctypes.get_last_error())
            return Path(name.value)
        finally:
            self.kernel.CloseHandle(handle)

    def _entries(self):
        snapshot = self.kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            item = _ProcessEntry()
            item.dwSize = ctypes.sizeof(item)
            advance = self.kernel.Process32FirstW
            while advance(snapshot, ctypes.byref(item)):
                advance = self.kernel.Process32NextW
                yield item.th32ProcessID, item.szExeFile.casefold()
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(snapshot)

    def processes(self):
        result = []
        for pid, name in self._entries():
            if name in ("steam.exe", "steamwebhelper.exe") and self._session_of(pid) == self.session:
                path = self._image(pid)
                if path is not None:
                    if path.name.casefold() != name:
                        raise ManagerError("Steam 进程信息在查询期间发生变化。")
                    result.append((pid, path))
        return result

    def game_state(self, roots, executable_names):
        for pid, name in self._entries():
            if name not in executable_names:
                continue
            path = self._image(pid)
            if path is not None:
                if path.name.casefold() != name:
                    return UNKNOWN
                if any(path.is_relative_to(root) for root in roots):
                    return RUNNING
        return STOPPED

    def delete_access(self, file):
        # Request DELETE without deleting or modifying the file.
        handle = self.kernel.CreateFileW(str(file), 0x10000, 7, None, 3, 0x200000, None)
        if handle == INVALID_HANDLE:
            error = ctypes.get_last_error()
            if error in (2, 3):
                return True
            if error in (32, 33, 1224):
                return False
            raise ctypes.WinError(error)
        self.kernel.CloseHandle(handle)
        return True


def _registry_paths():
    import winreg

    roots = [(winreg.HKEY_CURRENT_USER, 0), (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
             (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY)]
    for hive, view in roots:
        try:
            with winreg.OpenKey(hive, r"Software\Valve\Steam", 0, winreg.KEY_READ | view) as key:
                for name in ("SteamExe", "SteamPath", "InstallPath"):
                    try:
                        value, kind = winreg.QueryValueEx(key, name)
                    except OSError:
                        continue
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value:
                        path = Path(os.path.expandvars(value))
                        yield path if path.name.casefold() == "steam.exe" else path / "steam.exe"
        except OSError:
            continue


class SteamProcess:
    def __init__(self):
        self.windows = None

    def _api(self):
        if os.name != "nt":
            raise ManagerError("Steam 进程协调仅支持 Windows。")
        if self.windows is None:
            self.windows = _Windows()
        return self.windows

    @staticmethod
    def _file_id(path):
        if not path.is_absolute() or path.name.casefold() != "steam.exe":
            raise ManagerError("无法核验 Steam 启动路径。")
        info = file_stat(target_path(str(path.parent), path.name))
        if info is None:
            raise ManagerError(f"Steam 启动文件不存在：{path}")
        return identity(info)

    def inspect(self, directories):
        try:
            processes = self._api().processes()
            clients = [(pid, path) for pid, path in processes if path.name.casefold() == "steam.exe"]
            if not clients:
                if processes:
                    return SteamState(UNKNOWN, detail="仍检测到 Steam 客户端辅助进程，请待其退出后刷新。")
                return SteamState(STOPPED)
            paths = {path for _, path in clients}
            if len(paths) != 1:
                raise ManagerError("检测到多个 Steam 客户端路径，无法核验应退出的客户端。")
            executable = paths.pop()
            configured = {parent / "steam.exe" for value in directories if value
                          for parent in (Path(value), *Path(value).parents)}
            if executable not in configured and executable not in set(_registry_paths()):
                raise ManagerError(f"无法将 Steam 运行路径与设置或安装登记匹配：{executable}")
            return SteamState(RUNNING, executable, self._file_id(executable),
                              tuple(sorted(pid for pid, _ in clients)))
        except (ManagerError, OSError) as exc:
            return SteamState(UNKNOWN, detail=str(exc))

    @staticmethod
    def _wait(condition, timeout):
        deadline = monotonic() + timeout
        while not condition():
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            sleep(min(0.25, remaining))
        return True

    def _launch(self, client, *arguments):
        if self._file_id(client.executable) != client.file_id:
            raise ManagerError("Steam 启动文件已变化，请手动核验原客户端。")
        subprocess.Popen([str(client.executable), *arguments], cwd=client.executable.parent,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.CREATE_NO_WINDOW)

    def stopped(self, client):
        return not any(path.name.casefold() == "steam.exe" or path.is_relative_to(client.executable.parent)
                       for _, path in self._api().processes())

    def exit(self, client):
        self._launch(client, "-shutdown")
        if not self._wait(lambda: self.stopped(client), EXIT_TIMEOUT):
            raise ManagerError(f"Steam 未在 {EXIT_TIMEOUT} 秒内正常退出。请结束游戏或检查 Steam 提示后重试。")

    def wait_files(self, files):
        blocked = list(files)

        def released():
            blocked[:] = [path for path in blocked if not self._api().delete_access(path)]
            return not blocked

        if not self._wait(released, FILE_TIMEOUT):
            raise ManagerError(f"等待 {FILE_TIMEOUT} 秒后文件仍被占用：\n" + "\n".join(map(str, blocked)))

    def start(self, client):
        def running():
            processes = self._api().processes()
            paths = {path for _, path in processes if path.name.casefold() == "steam.exe"}
            return paths == {client.executable}

        if running():
            return
        if not self.stopped(client):
            raise ManagerError("检测到另一 Steam 客户端或残留辅助进程，请手动确认。")
        self._launch(client)
        if not self._wait(running, START_TIMEOUT):
            raise ManagerError(f"{START_TIMEOUT} 秒内未确认原 Steam 客户端已启动。")
