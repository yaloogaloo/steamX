"""v0.5.x resolver for differential tests. Runtime discovery uses Ludusavi."""

from itertools import chain
import os
from pathlib import Path
import re
import stat

from resourcemgr.filesystem import ManagerError, check_directories, is_link, raw_stat, relative_path
from resourcemgr.save_paths import (
    GENERIC_ROOTS, SETTINGS_NAMES, STEAM_ID_OFFSET, TOKEN, UNTAGGED_FILE_SOURCE, USER_SAVE_ROOTS,
    WILDCARDS, Discovery, SavePath, UnconfirmedSaveRule, WindowsSavePaths as SystemPaths,
    children, confirmed_file_scope, game_folder_key, has_save_files, pattern_parts, read_vdf,
    safe_directory, scopes_overlap, split_location,
)


class WindowsSavePaths(SystemPaths):
    def discover(self, appid, rules):
        if not rules:
            return Discovery((), ("Ludusavi 中没有该 AppID 的规则。",))
        notes, review, failures, found = [], [], [], {}
        uncertain = []
        completed = 0
        if len({record["name"] for record in rules}) > 1:
            review.append("同一 AppID 有多个规则标题，请核对候选路径。")
        for record in rules:
            for template, reason in record.get("excluded", {}).items():
                notes.append(f"排除 {template} · {reason}")
            if record["registry"]:
                notes.append("该游戏含注册表存档规则。本版本只处理文件。")
            entries = chain(((template, False) for template in record["paths"]),
                            ((template, True) for template in record.get("candidates", ())))
            for template, untagged in entries:
                try:
                    locations = list(self.locations(template, appid, record))
                    if not locations:
                        raise ManagerError("没有可用的 Steam 库、游戏目录或账号映射。")
                    for location, account in locations:
                        try:
                            item = self.scan_location(template, location, appid, account,
                                                      untagged=record if untagged else None)
                            completed += 1
                            scope = " · 已核验游戏专属范围及文件规则" if untagged and item else ""
                            notes.append(f"扫描 {location} · {'找到匹配' if item else '无匹配'}{scope}")
                            if item:
                                found.setdefault((Path(item.path), item.account, item.pattern), item)
                        except UnconfirmedSaveRule as exc:
                            uncertain.append(f"待核对 {template} · {exc}")
                        except (OSError, ManagerError) as exc:
                            failures.append(f"{location} · {exc}")
                except (OSError, ManagerError, UnicodeError) as exc:
                    failures.append(f"{template} · {exc}")
        if any(row.source == "automatic" for row in found.values()):
            notes.extend(uncertain)
        else:
            review.extend(uncertain)
        if failures:
            review.extend(failures)
        if found:
            state = "found"
        elif failures or any(record["registry"] for record in rules):
            state = "failed"
        elif completed and not review:
            state = "empty"
            notes.insert(0, "适用规则扫描完成，未发现存档文件。")
        else:
            state = "unknown"
            notes.insert(0, "没有可自动扫描的 Windows/Steam 文件存档规则。")
        return Discovery(tuple(found.values()), tuple(dict.fromkeys(notes)), tuple(dict.fromkeys(review)), state)

    def locations(self, template, appid, record):
        """Bind one rule at a time so profile paths do not depend on Steam installation."""
        template = template.replace("\\", "/")
        for folder, token in (
            ("appdata/locallow", "winLocalAppDataLow"), ("appdata/roaming", "winAppData"),
            ("appdata/local", "winLocalAppData"), ("saved games", "winSavedGames"),
            ("documents", "winDocuments"),
        ):
            prefix = f"<home>/{folder}"
            if template.casefold() == prefix or template.casefold().startswith(prefix + "/"):
                template = f"<{token}>" + template[len(prefix):]
                break
        tokens = {item.casefold() for item in TOKEN.findall(template)}
        if not TOKEN.match(template):
            raise ManagerError("规则缺少可信的起始目录。")
        in_userdata = "userdata" in template.casefold().split("/") or "steamuserdata" in tokens
        need_account = bool(tokens & {"storeuserid", "steamuserid"})
        need_library = bool(tokens & {"base", "game"} or "root" in tokens and not in_userdata)
        use_steam = need_library or need_account or bool(tokens & {"root", "steam", "steamuserdata"})
        for steam in self.steam if use_steam else (None,):
            libraries = self.libraries(steam) if need_library else [steam]
            accounts = self.accounts(steam) if need_account else [("", "")]
            for library in libraries:
                # Userdata belongs to the client even if the title was installed in another library.
                if in_userdata and library != steam and not tokens & {"base", "game"}:
                    continue
                installs = self.install_locations(library, appid, record, need_base="base" in tokens) \
                    if tokens & {"game", "base"} else [(None, None)]
                for name, base in installs:
                    for account, directory in accounts:
                        account_values = (directory,) if in_userdata else (
                            (account, str(int(account) + STEAM_ID_OFFSET)) if account else ("",)
                        )
                        for account_value in account_values:
                            values = {**self.folders, "winlocallow": self.folders.get("winlocalappdatalow"),
                                      "appid": str(appid), "steamappid": str(appid), "storegameid": str(appid),
                                      "game": name, "base": base, "root": steam if in_userdata else library,
                                      "steam": steam, "steamuserdata": steam / "userdata" if steam else None,
                                      "storeuserid": account_value, "steamuserid": account_value,
                                      "osusername": os.getenv("USERNAME", "")}
                            value = TOKEN.sub(lambda match: str(values.get(match[1].casefold()) or match[0]),
                                              template)
                            trust = values[TOKEN.match(template)[1].casefold()] if not TOKEN.search(value) else None
                            if TOKEN.search(value) or not trust:
                                raise ManagerError(f"无法解析路径变量：{value}")
                            if TOKEN.match(template)[1].casefold() == "base":
                                trust = library
                            yield self.normalize_location(value, Path(trust)), account

    @staticmethod
    def accounts(steam):
        accounts = []
        for item in children(steam / "userdata"):
            if item.name.isascii() and item.name.isdecimal() and (info := raw_stat(item)) \
                    and stat.S_ISDIR(info.st_mode) and not is_link(info):
                number = int(item.name)
                account = number - STEAM_ID_OFFSET if number >= STEAM_ID_OFFSET else number
                if 0 < account < 2**32:
                    accounts.append((str(account), item.name))
        return accounts

    @staticmethod
    def install_locations(library, appid, record, *, need_base):
        root = safe_directory(library)
        steamapps = root / "steamapps"
        app = read_vdf(steamapps / f"appmanifest_{appid}.acf").get("appstate", {})
        name = app.get("installdir") if isinstance(app, dict) and app.get("appid") == str(appid) else None
        names = [name] if isinstance(name, str) else record.get("install_dirs") or [record["name"]]
        result = []
        for name in names:
            try:
                relative = relative_path(name)
                base = safe_directory(steamapps / "common" / Path(*relative.parts))
            except (OSError, ManagerError):
                if len(names) == 1:
                    raise
                continue
            if not need_base or base.is_dir():
                result.append((relative.as_posix(), base))
        return result

    @staticmethod
    def normalize_location(value, trust):
        path = Path(value)
        if not path.is_absolute() or path.anchor.startswith("\\\\") or not trust.is_absolute():
            raise ManagerError("规则无法安全解析为本地绝对路径。")
        parts = []
        for part in path.parts[1:]:
            if part != "..":
                relative_path(part.replace("*", "x").replace("?", "x"))
                parts.append(part)
                continue
            previous = Path(path.anchor, *parts)
            if previous == trust or not previous.is_relative_to(trust) or any(
                any(mark in item for mark in WILDCARDS) for item in parts
            ):
                raise ManagerError("父级引用超出了可信目录，或位于通配符之后。")
            check_directories(previous)
            parts.pop()
        result = Path(path.anchor, *parts)
        if not result.is_relative_to(trust):
            raise ManagerError("规则超出了可信目录。")
        return result

    def scan_location(self, template, location, appid, account, *, untagged=None):
        anchor, pattern = split_location(location)
        kind = "directory"
        if pattern:
            pattern_parts(pattern)
        else:
            check_directories(anchor.parent)
            info = raw_stat(anchor)
            if info is not None and (is_link(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
                raise ManagerError(f"存档路径包含链接、重解析点或特殊文件：{anchor}")
            if info is not None and stat.S_ISREG(info.st_mode):
                kind = "file"
        actual = self.checked_account(anchor, appid, account)
        if untagged is not None:
            self.check_untagged(template, anchor, pattern, kind, appid, actual, untagged)
        if kind == "directory":
            self.check_scope(anchor, pattern)
        if untagged is not None:
            result = SavePath(str(anchor), kind, actual, template, UNTAGGED_FILE_SOURCE, pattern=pattern)
            return result if confirmed_file_scope(result) else None
        result = SavePath(str(anchor), kind, actual, template, "automatic", pattern=pattern)
        return result if has_save_files(result) else None

    def check_untagged(self, template, anchor, pattern, kind, appid, account, record):
        folder = anchor.parent if kind == "file" else anchor
        leaf = pattern.rsplit("/", 1)[-1] if pattern else anchor.name
        # A literal suffix or exact filename constrains the files, and does not establish game ownership.
        if not (pattern or kind == "file") or not re.fullmatch(r"[^/]+\.[A-Za-z0-9]{1,16}", leaf):
            raise UnconfirmedSaveRule("用途未标记，范围没有限定到具体文件或文件模式。")
        if Path(leaf).suffix.casefold() in {".cfg", ".ini", ".reg", ".log", ".dmp"} or (
            any(part.casefold() in SETTINGS_NAMES for part in template.replace("\\", "/").split("/"))
            or Path(leaf).stem.casefold() in SETTINGS_NAMES
        ):
            raise UnconfirmedSaveRule("用途未标记，文件范围可能包含配置。")
        bound_to_base = template.casefold().startswith(("<base>/", "<base>\\")) and (
            ".." not in template.replace("\\", "/").split("/")
        )
        bound_to_account = any(folder.is_relative_to(root / "userdata") for root in self.steam) and bool(account)
        roots = [root for name, root in self.folders.items() if name in USER_SAVE_ROOTS
                 and folder.is_relative_to(root)]
        aliases = {game_folder_key(name) for name in [record["name"], *record.get("install_dirs", ())]}
        generic = GENERIC_ROOTS | SETTINGS_NAMES | {"game", "data", "profiles", "projects", "savedata", "save"}
        aliases = {key for key in aliases if len(key) >= 4 and any(c.isalpha() for c in key) and key not in generic}
        bound_to_profile = any(
            part.casefold() not in GENERIC_ROOTS and game_folder_key(part) in aliases
            for root in roots for part in folder.relative_to(root).parts
        )
        if not (bound_to_base or bound_to_account or bound_to_profile):
            raise UnconfirmedSaveRule("用途未标记，无法从清单核验该目录只属于此游戏。")

        candidate = SavePath(str(anchor), kind, account, pattern=pattern)
        for excluded, reason in record.get("excluded", {}).items():
            if reason != "仅配置标签":
                continue
            for location, _ in self.locations(excluded, appid, record):
                base, config_pattern = split_location(location)
                config = SavePath(str(base), "directory" if config_pattern else "file", pattern=config_pattern)
                if scopes_overlap(candidate, config):
                    raise UnconfirmedSaveRule("文件范围可能与清单中的纯配置规则重叠。")

    def checked_account(self, candidate, appid, fallback):
        for root in self.steam:
            userdata = root / "userdata"
            if candidate.is_relative_to(userdata):
                parts = candidate.relative_to(userdata).parts
                if len(parts) < 3 or not parts[0].isascii() or not parts[0].isdecimal() or parts[1] != str(appid):
                    raise ManagerError("Steam userdata 规则必须限定账号和当前 AppID 下的存档范围。")
                return parts[0]
        return fallback

    def check_scope(self, anchor, pattern):
        roots = {*self.folders.values(), *self.steam}
        if len(anchor.parts) < 3 or anchor in roots or anchor.name.casefold() in GENERIC_ROOTS \
                and any(anchor.parent == root for root in roots):
            raise ManagerError("存档规则覆盖共用目录。")
        # Whole install directories contain game assets. A specific child or glob is required.
        if anchor.parent.name.casefold() == "common" and anchor.parent.parent.name.casefold() == "steamapps" \
                and (not pattern or pattern in ("*", "**", "*.*", "**/*")):
            raise ManagerError("存档规则覆盖整个游戏安装目录。")
        if anchor.name.casefold() == "steamapps" or (anchor.name.casefold() == "common"
                                                    and anchor.parent.name.casefold() == "steamapps"):
            raise ManagerError("存档规则覆盖共用 Steam 游戏目录。")

