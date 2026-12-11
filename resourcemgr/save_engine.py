"""Verified, offline Ludusavi previews. steamX retains ZIP and restore ownership."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess
from subprocess import DEVNULL, Popen
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from .filesystem import ManagerError, check_directories, file_stat
from .save_manifest import is_windows
from .save_paths import (
    FOLDERS, GENERIC_ROOTS, IGNORED_DIRS, STEAM_ID_OFFSET, TOKEN, WILDCARDS, Discovery, SavePath, WindowsSavePaths,
    game_folder_key, matches_scope, safe_directory,
)

ENGINE_VERSION = "0.31.0"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ENGINE_SHA256 = "5192fd1ef31b5718cdb787d3f41abdcca8682ba4cbad31812d44ca6630ec2c0c"
ENGINE_SOURCE = "ludusavi"
ENGINE_OUTPUT = 24 * 1024**2
CLOUD_METADATA = {"steam_autocloud.vdf", "remotecache.vdf"}
KNOWN_TOKENS = {*FOLDERS, "game", "base", "root", "storeuserid", "storegameid", "osusername"}
CONFIG_TERMS = {"config", "configs", "configuration", "settings", "preferences", "options"}
NON_SAVE_DIRS = IGNORED_DIRS | {
    ".launcher-cache", "mod", "mods", "moddata", "modconfigs", "unity", "playsets_backup",
}
SAVE_BUCKETS = {"savedata", "save data", "save games", "savegames", "saves"}
NON_SAVE_NAMES = re.compile(r"(?:game[_ -]?log|player(?:-prev)?[.]log|"
                            r"(?:account|alert|message|pdx)?[_ -]?settings|config|mod-trust-list|"
                            r"launcher-v[0-9]|dlc_(?:load|signature)|consolehistory|engineconsolesettings|analyticsdata)", re.IGNORECASE)
STEAM_MIRROR_ROOTS = {
    "<home>/saved games": "WinSavedGames", "<winsavedgames>": "WinSavedGames",
    "<winDocuments>".casefold(): "WinMyDocuments",
    "<winappdata>": "WinAppDataRoaming", "<winlocalappdata>": "WinAppDataLocal",
    "<winlocalappdatalow>": "WinAppDataLocalLow",
}


@dataclass(frozen=True)
class Rule:
    appid: int
    template: str
    role: str
    title: str
    install_dirs: tuple[str, ...]
    mirror_of: str = ""


def classify_rule(template, meta, install_dirs, title):
    """Classify the rule for candidate selection and supplemental previews."""
    if not any(is_windows(item) for item in (meta.get("when") or [{}])):
        return "exclude", "平台或商店不适用"
    tags = set(meta.get("tags") or ())
    if tags and not tags & {"save", "config"}:
        return "unsupported", "用途标签未知"
    pattern = template.replace("\\", "/")
    first = TOKEN.match(pattern)
    if (not first or first.end() == len(pattern) or pattern[first.end()] != "/"
            or any(token.casefold() not in KNOWN_TOKENS for token in TOKEN.findall(pattern))
            or ".." in pattern.split("/") or ":" in pattern
            or any(not part for part in pattern[first.end() + 1:].split("/"))):
        return "unsupported", "路径变量或结构不在 Windows/Steam 支持范围"
    parts = pattern[first.end() + 1:].split("/")
    literal = []
    for part in parts:
        if any(mark in part for mark in WILDCARDS):
            break
        literal.append(part)
    root = first[1].casefold()
    useful = [part for part in literal if part.casefold() not in GENERIC_ROOTS]
    if (root != "base" and not useful) or (root == "base" and not literal and parts == ["*"]):
        return "review", "规则范围没有限定到游戏专属目录"
    if tags and "save" not in tags:
        return "config", ""
    if not tags:
        aliases = {game_folder_key(value) for value in (title, *install_dirs)}
        aliases -= GENERIC_ROOTS | CONFIG_TERMS | {"game", "data", "save", "savedata"}
        names = {game_folder_key(value) for value in literal[:-1] if value != parts[-1]}
        # A terminal glob follows its directory. Its parent can itself be the game namespace.
        if len(literal) != len(parts):
            names = {game_folder_key(value) for value in literal}
        leaf = parts[-1]
        has_game_scope = root == "base" or bool(aliases & names) or (
            root == "root" and "userdata" in parts and "<storeuserid>" in pattern.casefold()
        )
        if (not has_game_scope or not re.fullmatch(r"[^/]+\.[A-Za-z0-9]{1,16}", leaf)
                or Path(leaf).suffix.casefold() in {".ini", ".cfg", ".log", ".dmp", ".reg"}
                or any(part.casefold() in CONFIG_TERMS for part in literal)):
            return "review", "未标记用途，无法确认游戏归属或具体文件范围"
    return ("mixed" if "config" in tags else "save" if tags else "untagged"), ""


TAIKO_RULE = "<winDocuments>/KoeiTecmo/Taiko5DX/SaveData/**/*.*"
TAIKO_SLOTS = {"data_sc0.bin", *(f"auto_data_sc{i}.bin" for i in range(20))}


@dataclass(frozen=True)
class FileDecision:
    appid: int
    original_path: str
    physical_path: str
    rules: tuple
    status: str
    reason: str
    policy_version: int = 1


class LudusaviProvider:
    def __init__(self, manifest, *, system=None, exe=None):
        self.manifest = manifest
        self.system = system or WindowsSavePaths()
        self.exe = exe or Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "vendor/ludusavi/ludusavi.exe"
        self.folders = self.system.folders
        self._host_local = host_local_appdata(self.folders.get("winlocalappdata"))
        self._installs = {}
        libraries = dict.fromkeys(root for steam in self.system.steam for root in self.system.libraries(steam))
        self._libraries = tuple(root for root in libraries if usable_directory(root))

    def installations(self, appid):
        if appid not in self._installs:
            self._installs[appid] = self.system.installed(appid)
        return self._installs[appid]

    def _preview(self, manifest, cancel, titles=()):
        check_directories(self.exe.parent)
        if not file_stat(self.exe):
            raise ManagerError("Ludusavi 引擎缺失。")
        with self.exe.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != ENGINE_SHA256:
                raise ManagerError("Ludusavi 引擎的 SHA-256 与发布版本不符。")
        with TemporaryDirectory(prefix=".save-engine-", dir=self.manifest.path.parent) as temporary:
            work = Path(temporary)
            (work / "config.yaml").write_text(json.dumps({
                "roots": [{"path": path.as_posix(), "store": "steam"} for path in self._libraries],
                "backup": {"path": (work / "preview").as_posix()},
            }), encoding="utf-8")
            raw = manifest if isinstance(manifest, bytes) else json.dumps(manifest, ensure_ascii=False).encode()
            (work / "manifest.yaml").write_bytes(raw)
            stdout, stderr = work / "stdout", work / "stderr"
            args = [str(self.exe), "--config", str(work), "--no-manifest-update",
                    "backup", "--preview", "--api", "--no-cloud-sync"]
            if titles:
                args.extend(("--", *titles))
            with stdout.open("wb") as output, stderr.open("wb") as errors:
                if cancel():
                    raise ManagerError("已取消存档扫描。")
                child = Popen(args, cwd=work, stdout=output, stderr=errors, stdin=DEVNULL,
                              creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
                deadline = monotonic() + 55
                try:
                    while child.poll() is None:
                        if cancel():
                            raise ManagerError("已取消存档扫描。")
                        if monotonic() >= deadline:
                            raise ManagerError("Ludusavi 扫描超时。")
                        if stdout.stat().st_size > ENGINE_OUTPUT or stderr.stat().st_size > 1024**2:
                            raise ManagerError("Ludusavi 扫描输出超过限制。")
                        sleep(0.04)
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
            if stdout.stat().st_size > ENGINE_OUTPUT or stderr.stat().st_size > 1024**2:
                raise ManagerError("Ludusavi 扫描输出超过限制。")
            warnings = stderr.read_text(encoding="utf-8", errors="replace").strip()
            diagnostic = f"Ludusavi 退出码 {child.returncode}" + (f" · {warnings[:1800]}" if warnings else "")
            try:
                return parse_preview(stdout.read_bytes(), titles or manifest, child.returncode, diagnostic)
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise ManagerError(f"引擎执行未完成或 JSON 合同无效 · {diagnostic}") from exc

    def _engine_path(self, template):
        pattern = template.replace("\\", "/")
        aliases = {"<winsavedgames>": "winsavedgames", "<home>/saved games": "winsavedgames",
                   "<home>/documents": "windocuments"}
        if self._host_local and pattern.casefold().startswith("<winlocalappdata>/"):
            return self._host_local.as_posix() + pattern[len("<winlocalappdata>"):]
        for prefix, name in aliases.items():
            if pattern.casefold().startswith(prefix + "/"):
                if name not in self.folders:
                    raise ManagerError(f"Windows Known Folder 未返回路径：{name}")
                folder = safe_directory(self.folders[name])
                if any(mark in str(folder) for mark in WILDCARDS):
                    raise ManagerError("无法安全表达重定向后的 Known Folder。")
                return folder.as_posix() + pattern[len(prefix):]
        return pattern

    def _projection(self, contexts):
        rules, payload = {}, {}
        for appid, (title, install_dirs, files, _) in contexts.items():
            for template, meta in files.items():
                role, _ = classify_rule(template, meta, install_dirs, title)
                config = bool(meta.get("tags")) and set(meta["tags"]) == {"config"}
                if not any(is_windows(clause) for clause in (meta.get("when") or [{}])):
                    continue
                targets = []
                if config or role in {"save", "mixed", "untagged"}:
                    try:
                        pattern = self._engine_path(template)
                    except (ManagerError, OSError):
                        pattern = template
                    # True Windows redirection can change a literal home-relative rule.
                    expected = self.folders.get("home")
                    changed_root = any(
                        template.casefold().startswith(prefix + "/") and expected
                        and self.folders.get(folder) != expected / display
                        for prefix, folder, display in (
                            ("<home>/saved games", "winsavedgames", "Saved Games"),
                            ("<home>/documents", "windocuments", "Documents"),
                        )
                    )
                    if config or changed_root or template.casefold().startswith("<winsavedgames>/") or (
                        self._host_local and template.casefold().startswith("<winlocalappdata>/")
                    ):
                        targets.append((pattern, "config" if config else role, ""))
                    if self.system.steam and not config:
                        source = template.replace("\\", "/")
                        for prefix, cloud_root in STEAM_MIRROR_ROOTS.items():
                            if source.casefold().startswith(prefix + "/"):
                                suffix = source[len(prefix):]
                                # Inside the AppID-scoped mirror it is the outer account that binds ownership.
                                targets.append(("<root>/userdata/<storeUserId>/<storeGameId>/ac/"
                                                f"{cloud_root}{suffix}", role, template))
                                break
                for pattern, purpose, mirror in targets:
                    key = f"steamx-rule-{len(rules):05}"
                    rules[key] = Rule(appid, template if purpose == "config" else (pattern if mirror else template),
                                      purpose, title, install_dirs, mirror)
                    payload[key] = {"steam": {"id": appid}, "installDir": dict.fromkeys(install_dirs, {}),
                                    "files": {pattern: meta}}
        return rules, payload

    def _account(self, path, appid, identity_rules):
        for steam in self.system.steam:
            userdata = steam / "userdata"
            if path.is_relative_to(userdata):
                parts = path.relative_to(userdata).parts
                if len(parts) < 4 or parts[1] != str(appid):
                    raise ManagerError(f"文件超出当前游戏的 Steam userdata 范围：{path}")
                return short_account(parts[0])
        for part in reversed(path.parent.parts):
            account = short_account(part)
            if account and any(self._within_rule(path, rule, account) for rule in identity_rules):
                return account
        return ""

    def _within_rule(self, path, rule, account):
        try:
            template = self._engine_path(rule.template)
        except (OSError, ManagerError):
            return False
        first = TOKEN.match(template)
        if first is None:
            declared = Path(template)
            split = next((i for i, part in enumerate(declared.parts)
                          if TOKEN.search(part) or any(c in part for c in WILDCARDS)), len(declared.parts))
            bases = (Path(*declared.parts[:split]),)
            tail = "/".join(declared.parts[split:])
        else:
            name = first[1].casefold()
            tail = template[first.end() + 1:]
            if name == "root":
                bases = self._libraries
            elif name == "base":
                bases = [base for _, base in self.installations(rule.appid)]
                bases += [root / "steamapps" / "common" / title for root in self._libraries
                          for title in rule.install_dirs]
            else:
                base = self.folders.get(name)
                bases = (base,) if base is not None else ()
        has_account_token = "<storeuserid>" in tail.casefold()
        values = {"storegameid": str(rule.appid), "storeuserid": account or "unverified-account",
                  "game": "*", "osusername": os.getenv("USERNAME", "")}
        tail = TOKEN.sub(lambda item: values.get(item[1].casefold(), "unverified-variable"), tail)
        for root in bases:
            if not path.is_relative_to(root):
                continue
            if not tail:
                return True
            if not any(mark in tail for mark in WILDCARDS):
                if path.is_relative_to(root / tail):
                    return True
            elif matches_scope(tail, path.relative_to(root).as_posix()):
                return True
            if has_account_token and account and account.isascii() and account.isdecimal():
                full_account = str(STEAM_ID_OFFSET + int(account))
                expanded = "/".join(full_account if part == account else part for part in tail.split("/"))
                if any(mark in expanded for mark in WILDCARDS):
                    if matches_scope(expanded, path.relative_to(root).as_posix()):
                        return True
                elif path.is_relative_to(root / expanded):
                    return True
        return False

    def _check_file(self, source, data, appid, account_rules):
        allowed = (*self.folders.values(), *([self._host_local] if self._host_local else ()), *self._libraries,
                   *(base for _, base in self.installations(appid)))
        safe_directory(source.parent)
        if len(source.parts) < 3 or not any(source.is_relative_to(root) for root in allowed):
            raise ManagerError(f"文件不在可核验的 Windows 或 Steam 根内：{source}")
        if (not isinstance(data, dict) or data.get("failed") or data.get("ignored")
                or data.get("redirected") or data.get("change") not in {"New", "Same", "Different"}
                or type(data.get("bytes")) is not int or data["bytes"] < 0):
            raise ManagerError(f"Ludusavi 报告文件未完整读取：{source}")
        if (info := file_stat(source)) is None or info.st_size != data["bytes"]:
            raise ManagerError(f"存档在扫描时改变或无法读取：{source}")
        return FoundFile(str(source), self._account(source, appid, account_rules), info.st_size)

    @staticmethod
    def _consume_rule(sources, rule):
        leaf = rule.template.replace("\\", "/").rsplit("/", 1)[-1]
        if rule.role == "config" or (Path(leaf).suffix and not any(mark in leaf for mark in WILDCARDS)):
            return sources, 0
        candidates = [(file, account, size) for file, account, size in sources
                      if not NON_SAVE_NAMES.match(file.stem)
                      and file.suffix.casefold() not in {".ini", ".cfg"}
                      and not any(part.casefold() in NON_SAVE_DIRS for part in file.parent.parts)]
        # A directory-level rule can include an application workspace beside a dedicated save bucket.
        # If the rule itself already names a save bucket, a game may have valid files at all levels.
        if rule.role in {"save", "mixed"} and not any(
            part.casefold() in SAVE_BUCKETS for part in rule.template.split("/")
        ):
            buckets = [item for item in candidates
                       if any(part.casefold() in SAVE_BUCKETS for part in item[0].parent.parts)]
            if buckets:
                outside = [item for item in candidates if item not in buckets]
                # Keep independent slot trees. Narrow only a shared parent with workspace artifacts.
                if len(sources) - len(candidates) >= 5 and outside:
                    candidates = buckets
        return candidates, len(sources) - len(candidates)

    def _scan_group(self, payload, titles, cancel, deadline):
        """Retry only an ambiguous group, with a shared time budget."""
        if not titles:
            return {}, {}, ()
        try:
            def interrupted():
                return cancel() or monotonic() >= deadline
            if interrupted():
                raise ManagerError("存档扫描已取消或超时。")
            result = self._preview(payload, interrupted, titles)
            return result, {}, getattr(result, "diagnostics", ())
        except (OSError, ManagerError) as exc:
            if len(titles) > 1 and not cancel() and monotonic() < deadline:
                middle = len(titles) // 2
                left, left_errors, left_notes = self._scan_group(payload, titles[:middle], cancel, deadline)
                right, right_errors, right_notes = self._scan_group(payload, titles[middle:], cancel, deadline)
                return {**left, **right}, {**left_errors, **right_errors}, (*left_notes, *right_notes)
            return {}, dict.fromkeys(titles, str(exc)), ()

    def discover_many(self, appids, cancel=lambda: False):
        results, contexts = {}, {}
        for appid in dict.fromkeys(appids):
            if not appid:
                results[appid] = Discovery((), ("尚未关联 Steam AppID。",))
                continue
            entries = self.manifest.engine_entries(appid)
            if len(entries) != 1:
                reason = "清单没有此 AppID 条目。" if not entries else "AppID 对应多个标题，请确认游戏身份。"
                results[appid] = Discovery((), (reason,), state="unsupported" if not entries else "review")
                continue
            title, item = entries[0]
            contexts[appid] = (title, tuple((item.get("installDir") or {}).keys()) or (title,),
                               item.get("files") or {}, item.get("registry") or {})
        if not contexts:
            return results
        raw = self.manifest.engine_raw()
        native, native_errors, native_notes = self._scan_group(
            raw, tuple(dict.fromkeys(c[0] for c in contexts.values())), cancel, monotonic() + 100)
        rules, projection = self._projection(contexts)
        supplements, supplement_errors, supplement_notes = self._scan_group(
            projection, tuple(projection), cancel, monotonic() + 75)
        by_appid = defaultdict(list)
        for key, rule in rules.items():
            by_appid[rule.appid].append((key, rule))
        for appid, context in contexts.items():
            results[appid] = self._finish_game(appid, context, native.get(context[0]),
                native_errors.get(context[0]), by_appid[appid], supplements, supplement_errors,
                (*native_notes, *supplement_notes))
        return results

    def _finish_game(self, appid, context, native, native_error, rules, supplements, supplement_errors, engine_notes):
        title, install_dirs, files, registry = context
        notes = [f"AppID {appid} · {title}"]
        review, errors = [], [native_error] if native_error else []
        faults = {}
        account_rules, positive, config_rules, review_rules = [], [], [], []
        for template, meta in files.items():
            role, reason = classify_rule(template, meta, install_dirs, title)
            notes.append(f"{role} · {template}" + (f" · {reason}" if reason else ""))
            if role == "exclude":
                continue
            rule = Rule(appid, template, role, title, install_dirs)
            if role == "config":
                config_rules.append(rule)
            else:
                if "<storeuserid>" in template.casefold():
                    account_rules.append(rule)
                if role in {"save", "mixed", "untagged"}:
                    positive.append(rule)
                elif role in {"review", "unsupported"}:
                    review.append(f"{template} · {reason}")
                    review_rules.append(rule)
        if any((not rule.get("tags") or "save" in rule["tags"])
               and any(is_windows(clause) for clause in (rule.get("when") or [{}]))
               for rule in registry.values()):
            review.append("上游包含注册表存档，当前仅支持文件。")
        native = native or {}
        raw_files = native.get("files", {})
        if native and (native.get("decision") != "Processed" or native.get("errors")
                       or not isinstance(raw_files, dict)):
            errors.append("原生预览报告部分失败、忽略或无效文件清单。")
            raw_files = {}
        if any(entry.get("failed") or entry.get("ignored") for entry in (native.get("registry") or {}).values()):
            errors.append("原生预览报告无法核验的注册表条目。")
        if native.get("registry") and not registry:
            review.append("引擎返回无法归因的注册表项目。")
        excluded = {Path(name) for name in raw_files
                    if any(self._within_rule(Path(name), rule, "*") for rule in config_rules)}
        for path in sorted(excluded):
            notes.append(f"排除 · 纯配置规则 · {path}")
        for key, rule in rules:
            if rule.role != "config":
                continue
            entry = supplements.get(key, {})
            # Config bytes do not take part in a backup. Only paths and scope provenance matter.
            config_matches = entry.get("files", {})
            if isinstance(config_matches, dict):
                for name in config_matches:
                    path = Path(name)
                    if self._within_rule(path, rule, "*"):
                        excluded.add(path)
                        notes.append(f"排除 · 纯配置规则 · {path}")
            if key in supplement_errors or entry and (entry.get("decision") != "Processed"
                                                     or not isinstance(config_matches, dict)):
                if any(self._within_rule(Path(name), rule, "*") and Path(name) not in excluded
                       for name in raw_files):
                    errors.append(f"配置用途核验失败，且与原生文件清单重叠 · {rule.template}")
                else:
                    notes.append(f"独立配置预览异常，不影响此次存档范围 · {rule.template}")
        sources = {}
        uncertain = set()
        observed = {Path(name): name for name in raw_files}
        provenance = {}
        taiko = (appid == 1842810 and title == "Taiko Risshiden V DX"
                 and files.get(TAIKO_RULE) == {"when": [{"os": "windows", "store": "steam"}]}
                 and "Taiko5DX" in install_dirs)
        verified_slots = set()
        scoped = defaultdict(dict)
        implicit_files = {}

        def matching(path, rule):
            return self._within_rule(path, rule, "*")

        for name in raw_files:
            path = Path(name)
            if path in excluded or ignored_file(path):
                continue
            data = raw_files[name]
            if not isinstance(data, dict) or data.get("failed") or data.get("ignored") or not path.is_absolute():
                faults[str(path.parent)] = f"引擎返回无效文件记录：{name}"
                uncertain.add(path)
                continue
            matched = [rule for rule in (*positive, *review_rules) if matching(path, rule)]
            provenance[path] = tuple(rule.template for rule in matched)
            if taiko and TAIKO_RULE in provenance[path]:
                try:
                    member = self._check_file(path, raw_files[name], appid, account_rules)
                    if (path.parent == self.folders["windocuments"] / "KoeiTecmo/Taiko5DX/SaveData"
                            and path.name.casefold() in TAIKO_SLOTS and member.size == 549250):
                        with path.open("rb") as stream:
                            if stream.read(16) == b"Taikoku5" + bytes(8):
                                stream.seek(0)
                                info = os.fstat(stream.fileno())
                                digest = file_digest(stream, "sha256").hexdigest()
                                sources[path] = FoundFile(member.path, member.account, member.size, str(path.parent),
                                                          digest, info.st_ino, info.st_mtime_ns)
                                verified_slots.add(name)
                                continue
                except (ManagerError, OSError) as exc:
                    faults[str(path.parent)] = str(exc)
                uncertain.add(path)
                continue
            authorized = [rule for rule in matched if rule in positive]
            if authorized:
                for rule in authorized:
                    scoped[rule][name] = data
                continue
            implicit = any(path.is_relative_to(root / "userdata") and
                           len(parts := path.relative_to(root / "userdata").parts) >= 4 and
                           parts[1] == str(appid) and parts[2].casefold() == "remote"
                           for root in self.system.steam)
            if implicit and not matched and (positive or not files):
                implicit_files[name] = data
            else:
                uncertain.add(path)
                notes.append(f"待核对 · 文件缺少已确认规则 · {path}")
        if taiko and not uncertain:
            review = [reason for reason in review if not reason.startswith(TAIKO_RULE + " ·")]
        counts = {"native_count": len(raw_files)}
        for rule, entries in scoped.items():
            self._consume_entries(entries, appid, [rule], account_rules, excluded, sources, notes, faults)
        if implicit_files:
            self._consume_entries(implicit_files, appid, positive, account_rules, excluded, sources, notes, faults)

        for key, rule in rules:
            if rule.role == "config":
                continue
            entry = supplements.get(key)
            if key in supplement_errors or entry and (entry.get("decision") != "Processed"
                                                      or not isinstance(entry.get("files"), dict)):
                errors.append(f"补充范围扫描不完整 · {rule.template} · {supplement_errors.get(key, '')}")
                continue
            if entry:
                relevant = {}
                for name, metadata in entry["files"].items():
                    path = Path(name)
                    if ignored_file(path):
                        notes.append(f"排除 · 同步标记、日志、截图或缓存 · {path}")
                        continue
                    try:
                        account = self._account(path, appid, account_rules)
                        # Ignore the engine's implicit same-app userdata outside this specific supplement.
                        if self._within_rule(path, rule, account or "*"):
                            relevant[name] = metadata
                            observed[path] = name
                            provenance[path] = (*provenance.get(path, ()), rule.mirror_of or rule.template)
                    except (OSError, ManagerError) as exc:
                        errors.append(str(exc))
                self._consume_entries(relevant, appid, [rule], account_rules, excluded,
                                      sources, notes, faults)
        uncertain.difference_update(sources)
        if uncertain and not review:
            review.append("存在用途未确认的文件。")
        counts["unresolved_count"] = len(uncertain)
        decisions = []
        for path, original in observed.items():
            templates = provenance.get(path, ())
            if path in excluded:
                templates = tuple(rule.template for rule in config_rules if matching(path, rule)) or templates
            if path in sources:
                status = "CONFIRMED"
                reason = "进度槽路径、大小及二进制结构已核验" if original in verified_slots else "通过存档范围和文件安全核验"
            elif path in uncertain or str(path.parent) in faults:
                status, reason = "REVIEW", faults.get(str(path.parent), "缺少已确认的文件用途")
            else:
                status = "EXCLUDED"
                reason = next((line for line in notes if line.startswith("排除") and line.endswith(str(path))), "配置、标记或用途过滤")
            if not templates:
                templates = tuple(template for template in files if matching(path, Rule(appid, template, "", title, install_dirs)))
            rules_used = tuple((key, files[key].get("when", [])) for key in dict.fromkeys(templates) if key in files)
            decisions.append(FileDecision(appid, original, str(path.resolve(strict=False)) if path.is_absolute() and path in sources else str(path), rules_used, status, reason))
        counts["decisions"] = tuple(decisions)
        rows = tuple(sources.values())
        notes.append(f"原生文件 {len(raw_files)} 个 · 安全候选 {len(rows)} 个")
        if rows:
            notes.extend(f"扫描范围 · {root.account or 'Windows 用户'} · {root.path}" for root in self._roots(rows))
        roots = self._roots(rows)
        if errors:
            return Discovery((), (*errors, "失败阶段 · 引擎预览或存档文件校验",
                                  "处理建议 · 查看详细诊断并重试，先保留现有存档和历史备份。",
                                  *notes, *engine_notes), state="failed", files=rows, **counts)
        if rows:
            return Discovery(roots, (*notes, *engine_notes), tuple(review), "found", rows, tuple(faults.items()), **counts)
        if faults:
            return Discovery((), (*faults.values(), *notes, *engine_notes), state="failed", **counts)
        state = "review" if review and positive else "unsupported" if not positive else "empty"
        if review and any("范围" in reason or "未标记" in reason for reason in review):
            state = "review"
        return Discovery((), (*notes, *engine_notes), tuple(review), state, **counts)

    @staticmethod
    def _roots(rows):
        scopes = {(Path(entry.origin or Path(entry.path).parent), entry.account) for entry in rows}
        roots = {}
        for folder, account in sorted(scopes, key=lambda item: (len(item[0].parts), str(item[0]), item[1])):
            roots.setdefault(folder, SavePath(str(folder), "directory", account, source=ENGINE_SOURCE))
        return tuple(roots.values())

    def _origin(self, path, rules, account):
        """Use a verified rule only to group discovered files into physical volumes."""
        candidates = []
        for rule in rules:
            if not self._within_rule(path, rule, account or "*"):
                continue
            parts = rule.template.replace("\\", "/").split("/")[1:]
            literal = []
            for part in parts:
                if any(mark in part for mark in WILDCARDS):
                    break
                literal.append(part)
            if not literal:
                continue
            terminal = literal[-1].casefold()
            if terminal == "<storeuserid>" and account:
                terminal_names = {account, str(STEAM_ID_OFFSET + int(account))}
            elif TOKEN.search(terminal):
                continue
            else:
                terminal_names = {terminal}
            if path.name.casefold() in terminal_names:
                candidates.append(path.parent)
                continue
            ancestor = next((parent for parent in path.parents if parent.name.casefold() in terminal_names), None)
            if ancestor is not None:
                candidates.append(ancestor)
        if candidates:
            return min(candidates, key=lambda candidate: len(candidate.parts))
        for steam in self.system.steam:
            userdata = steam / "userdata"
            if path.is_relative_to(userdata):
                parts = path.relative_to(userdata).parts
                if len(parts) > 3 and parts[2].casefold() == "remote":
                    return userdata.joinpath(*parts[:3])
        return path.parent

    def _consume_entries(self, entries, appid, positive, account_rules, excluded, sources, notes, faults):
        candidates = []
        for filename, data in entries.items():
            path = Path(filename)
            if path in excluded:
                continue
            if ignored_file(path):
                notes.append(f"排除 · 同步标记、日志或缓存 · {path}")
                continue
            if path.name.casefold() == "check" and isinstance(data, dict) and data.get("bytes") == 0:
                notes.append(f"排除 · 空检查标记 · {path}")
                continue
            if path.parent.name.casefold() in CONFIG_TERMS and not any(
                self._within_rule(path, rule, "*") and rule.template.split("/")[-2].casefold() in CONFIG_TERMS
                for rule in positive
            ):
                notes.append(f"排除 · 独立配置目录 · {path}")
                continue
            candidates.append((path, "", 0))
        if candidates and positive:
            # An explicit file rule preserves its named save. For broad rules apply purpose policy once
            # to the native set. Other native files are retained unless positively identified as non-save.
            explicit = [rule for rule in positive if Path(rule.template.replace("\\", "/").rsplit("/", 1)[-1]).suffix
                        and not any(mark in rule.template.rsplit("/", 1)[-1] for mark in WILDCARDS)]
            broad = next((rule for rule in positive if rule not in explicit), positive[0])
            eligible, _ = self._consume_rule(candidates, broad)
            allowed = {entry[0] for entry in eligible}
            allowed.update(path for path, _, _ in candidates
                           if any(self._within_rule(path, rule, "*") for rule in explicit))
        else:
            allowed = {entry[0] for entry in candidates}
        considered = {path for path, _, _ in candidates}
        for filename, data in entries.items():
            source = Path(filename)
            if source not in allowed:
                if source in considered:
                    notes.append(f"排除 · 已识别配置或工作区文件 · {source}")
                continue
            try:
                member = self._check_file(source, data, appid, account_rules)
                origin = self._origin(source, positive, member.account)
                with source.open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    digest = file_digest(stream, "sha256").hexdigest()
                sources[source] = FoundFile(member.path, member.account, member.size, str(origin),
                                            digest, info.st_ino, info.st_mtime_ns)
            except (OSError, ManagerError) as exc:
                faults[str(source.parent)] = str(exc)


@dataclass(frozen=True)
class FoundFile:
    path: str
    account: str
    size: int
    origin: str = ""
    sha256: str = ""
    inode: int = 0
    mtime_ns: int = 0


def usable_directory(root):
    try:
        return safe_directory(root).is_dir()
    except (OSError, ManagerError):
        return False


def ignored_file(path):
    return (path.name.casefold() in CLOUD_METADATA or path.suffix.casefold() in {".log", ".dmp"}
            or any(part.casefold() in IGNORED_DIRS for part in path.parent.parts))


def host_local_appdata(known):
    """Resolve the configured desktop folder when this process sees an AppContainer view."""
    if os.name != "nt" or not known or not any(part.startswith("#!sandbox.") for part in known.parts):
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, "Local AppData")
        folder = safe_directory(Path(os.path.expandvars(value)))
        if folder != known and folder.is_dir() and not any(mark in str(folder) for mark in WILDCARDS):
            return folder
    except (OSError, ManagerError, TypeError):
        pass
    return None


def short_account(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 17:
        return ""
    number = int(value)
    if number >= STEAM_ID_OFFSET:
        number -= STEAM_ID_OFFSET
    return str(number) if 0 < number < 2**32 else ""


class Preview(dict):
    def __init__(self, entries, diagnostics):
        super().__init__(entries)
        self.diagnostics = (diagnostics,)


def parse_preview(raw, titles, returncode, diagnostic):
    result = json.loads(raw, object_pairs_hook=unique_fields)
    groups = result["games"]
    overall = result["overall"]
    issues = result.get("errors") or {}
    failed = [entry for entry in groups.values() if entry.get("decision") != "Processed"
              or entry.get("errors") or any(file.get("failed") or file.get("ignored")
                   for file in (*entry.get("files", {}).values(), *entry.get("registry", {}).values()))]
    processed = sum(entry.get("decision") == "Processed" for entry in groups.values())
    if (set(groups) - set(titles) or overall["totalGames"] != len(groups)
            or overall["processedGames"] != processed
            or set(issues) - {"someGamesFailed"}
            or (returncode != 0 or issues) and not (issues.get("someGamesFailed") and failed)):
        raise ValueError("preview failed or is not attributable")
    return Preview(groups, diagnostic)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate preview JSON key")
        result[key] = value
    return result
