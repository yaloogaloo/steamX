"""Download the public Ludusavi data and keep a validated offline AppID index."""

from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from hashlib import sha256
from pathlib import Path
import json
import os
from subprocess import TimeoutExpired, run
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import yaml

from .filesystem import ManagerError, check_directories, file_stat

URL = "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/refs/heads/data/data/manifest.yaml"
LIMIT = 40 * 1024**2
INDEX_VERSION = 3


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_windows(rule):
    return rule.get("os") in (None, "windows") and rule.get("store") in (None, "steam")


def parse_manifest(raw):
    if len(raw) > LIMIT:
        raise ManagerError("存档路径数据集超出大小限制。")
    try:
        games = yaml.load(raw, Loader=yaml.CSafeLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ManagerError("无法解析 Ludusavi 数据集。") from exc
    if not isinstance(games, dict):
        raise ManagerError("Ludusavi 数据集格式有误。")
    return games


def index_manifest(raw):
    games = parse_manifest(raw)
    index = {}
    for name, entry in games.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        primary = (entry.get("steam") or {}).get("id")
        alternatives = (entry.get("id") or {}).get("steamExtra") or []
        appids = {appid for appid in (primary, *alternatives)
                  if type(appid) is int and 0 < appid < 2**32}
        if not appids:
            continue
        templates, mixed, candidates, excluded = [], [], [], {}
        for template, rule in (entry.get("files") or {}).items():
            tags = set(rule.get("tags") or [])
            if not any(is_windows(item) for item in (rule.get("when") or [{}])):
                excluded[template] = "平台或商店不适用"
            elif "save" in tags:
                templates.append(template)
                if "config" in tags:
                    mixed.append(template)
            elif tags:
                excluded[template] = "仅配置标签" if tags == {"config"} else "用途标签无法识别"
            else:
                candidates.append(template)
        registry = [path for path, rule in (entry.get("registry") or {}).items()
                    if (not rule.get("tags") or "save" in rule["tags"])
                    and any(is_windows(item) for item in (rule.get("when") or [{}]))]
        launch = [path for path, rules in (entry.get("launch") or {}).items()
                  if any(any(is_windows(item) for item in (rule.get("when") or [{}])) for rule in rules)]
        record = {"name": name, "paths": templates, "mixed": mixed, "candidates": candidates,
                  "excluded": excluded, "registry": registry, "launch": launch,
                  "install_dirs": list(entry.get("installDir") or {})}
        for appid in appids:
            index.setdefault(str(appid), []).append(record)
    if not index:
        raise ManagerError("Ludusavi 数据集没有 Steam AppID。")
    return index


class SaveManifest:
    def __init__(self, data):
        self.path = Path(data) / "save-manifest.zip"
        self._info = None
        self._index = None
        self._engine_index = None
        self.opener = build_opener(NoRedirect())

    def _read(self, key):
        check_directories(self.path.parent)
        if file_stat(self.path) is None:
            return b""
        try:
            with ZipFile(self.path) as archive:
                member = archive.getinfo(key)
                if member.file_size > LIMIT:
                    raise ValueError(key)
                return archive.read(member)
        except (OSError, BadZipFile, KeyError, ValueError) as exc:
            raise ManagerError("本地存档路径缓存无法读取，可手动更新。") from exc

    def _load(self, key):
        try:
            data = json.loads(self._read(key) or b"{}")
            if isinstance(data, dict):
                return data
        except ValueError as exc:
            raise ManagerError("本地存档路径索引无法读取，可手动更新。") from exc
        raise ManagerError("本地存档路径索引格式无效，可手动更新。")

    def info(self):
        if self._info is None:
            self._info = self._load("info.json")
        return self._info

    def rules(self, appid):
        if self._index is None:
            info = self.info()
            if info and info.get("index_version") != INDEX_VERSION:
                raw = self._read("manifest.yaml")
                if sha256(raw).hexdigest() != info.get("version"):
                    raise ManagerError("本地 Ludusavi 原始清单摘要不符，请手动更新。")
                index = index_manifest(raw)
                self._write(raw, index, {**info, "appids": len(index), "index_version": INDEX_VERSION})
            else:
                self._index = self._load("index.json")
        return self._index.get(str(appid), [])

    def engine_raw(self):
        raw = self._read("manifest.yaml")
        if sha256(raw).hexdigest() != self.info().get("version"):
            raise ManagerError("本地 Ludusavi 原始清单摘要不符，请手动更新。")
        return raw

    def engine_entries(self, appid):
        if self._engine_index is None:
            games = parse_manifest(self.engine_raw())
            index = {}
            for title, item in games.items():
                if not isinstance(title, str) or not isinstance(item, dict):
                    continue
                target = title
                visited = {target}
                resolved = item
                while isinstance(resolved.get("alias"), str):
                    target = resolved["alias"]
                    if target in visited or len(visited) >= 16 or not isinstance(games.get(target), dict):
                        raise ManagerError(f"Ludusavi 游戏别名无法解析：{title}")
                    visited.add(target)
                    resolved = games[target]
                primary = (item.get("steam") or {}).get("id")
                extra = (item.get("id") or {}).get("steamExtra") or []
                for key in {primary, *extra}:
                    if type(key) is int and 0 < key < 2**32:
                        index.setdefault(key, {})[target] = resolved
            self._engine_index = index
        return tuple(self._engine_index.get(appid, {}).items())

    def refresh(self):
        try:
            current = self.info()
        except ManagerError:
            current = {}
        headers = {"User-Agent": "steamX/0.5.3"}
        if current.get("etag"):
            headers["If-None-Match"] = current["etag"]
        try:
            with self.opener.open(Request(URL, headers=headers), timeout=18) as response:
                raw = response.read(LIMIT + 1)
                etag = response.headers.get("ETag", "")
            return self.install(raw, etag)
        except HTTPError as exc:
            if exc.code == 304 and current:
                return current
            raise ManagerError(f"Ludusavi 更新失败（HTTP {exc.code}）。此前缓存已保留。") from exc
        except (OSError, URLError) as exc:
            if os.name != "nt":
                raise ManagerError("Ludusavi 下载失败。此前缓存已保留。") from exc
            response = self._windows_download(current.get("etag", ""))
            return current if response is None else self.install(*response)

    def _windows_download(self, etag):
        """Windows' built-in HTTPS client also supports system proxy and TLS policy."""
        executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
        if not executable.is_file():
            raise ManagerError("Ludusavi 下载失败。此前缓存已保留。")
        check_directories(self.path.parent, create=True)
        with TemporaryDirectory(prefix=".manifest-fetch-", dir=self.path.parent) as tmp:
            raw, headers = Path(tmp) / "manifest", Path(tmp) / "headers"
            args = [str(executable), "--disable", "--silent", "--show-error", "--proto", "=https",
                    "--connect-timeout", "8", "--max-time", "24", "--max-filesize", str(LIMIT),
                    "--output", str(raw), "--dump-header", str(headers), "--write-out", "%{http_code}",
                    "--user-agent", "steamX/0.5.3"]
            if etag and "\r" not in etag and "\n" not in etag:
                args.extend(("--header", f"If-None-Match: {etag}"))
            try:
                response = run([*args, URL], capture_output=True, timeout=26, creationflags=0x08000000)
            except (OSError, TimeoutExpired) as exc:
                raise ManagerError("Ludusavi 下载失败。此前缓存已保留。") from exc
            status = response.stdout.strip()
            if response.returncode == 0 and status == b"304" and etag:
                return None
            if response.returncode != 0 or status != b"200" or not raw.is_file() or raw.stat().st_size > LIMIT:
                raise ManagerError("Ludusavi 下载失败。此前缓存已保留。")
            final = headers.read_bytes().rstrip().split(b"\r\n\r\n")[-1]
            metadata = BytesHeaderParser().parsebytes(final.partition(b"\n")[2])
            return raw.read_bytes(), metadata.get("ETag", "")

    def install(self, raw, etag):
        index = index_manifest(raw)
        info = {"version": sha256(raw).hexdigest(), "etag": etag, "appids": len(index),
                "index_version": INDEX_VERSION,
                "updated": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")}
        self._write(raw, index, info)
        return info

    def _write(self, raw, index, info):
        check_directories(self.path.parent, create=True)
        file_stat(self.path)
        with NamedTemporaryFile(dir=self.path.parent, prefix=".save-manifest-", delete=False) as stream:
            pending = Path(stream.name)
        try:
            with pending.open("wb") as stream:
                with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
                    archive.writestr("manifest.yaml", raw)
                    archive.writestr("info.json", json.dumps(info, ensure_ascii=False))
                    archive.writestr("index.json", json.dumps(index, ensure_ascii=False))
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(self.path)
        finally:
            pending.unlink(missing_ok=True)
        self._info, self._index = info, index
        self._engine_index = None
