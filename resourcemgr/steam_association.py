"""Archive intake and Steam identity suggestions operate in separate phases."""

from collections import Counter
from dataclasses import dataclass
import sqlite3

from .filesystem import ManagerError
from .game_matcher import Match, identify
from .service import DuplicateArchive
from .steam_metadata import SearchHit


@dataclass(frozen=True)
class Intake:
    filename: str
    package_id: str
    game_id: str
    name: str
    explicit: bool
    appid: int | None


@dataclass(frozen=True)
class Review:
    game_id: str
    label: str
    result: str
    options: tuple[SearchHit, ...] = ()
    package_id: str = ""
    pending: bool = False


@dataclass(frozen=True)
class Report:
    automatic: int = 0
    explicit: int = 0
    pending: int = 0
    failed: int = 0
    duplicates: int = 0
    rows: tuple[Review, ...] = ()
    history: bool = False

    @property
    def message(self):
        prefix = "历史补全" if self.history else "ZIP 导入"
        parts = [f"{prefix} · 自动关联 {self.automatic} · 手动指定 {self.explicit}"
                 f" · 待确认或未识别 {self.pending} · 失败 {self.failed}"]
        if self.duplicates:
            parts.append(f" · 重复 {self.duplicates}")
        return "".join(parts)


@dataclass(frozen=True)
class IntakeBatch:
    items: tuple[Intake, ...]
    report: Report

    @property
    def message(self):
        return f"已保管 {len(self.items)} 个资源包 · 等待后台识别"


def stage_intake(manager, paths, target):
    items, rows = [], []
    duplicates = failed = 0
    for path in paths:
        try:
            if path.suffix.casefold() != ".zip":
                raise ManagerError("请选择 ZIP 压缩包。")
            result = manager.import_resource(path, game_id=target, unique_local=target is None)
            row = manager.identity.get(result.game_id)
            name = manager.game_name(result.game_id)
            items.append(Intake(path.name, result.package_id, result.game_id, name, target is not None,
                                row["appid"] if row else None))
        except DuplicateArchive:
            duplicates += 1
            rows.append(Review("", path.name, "已入库，跳过重复 ZIP。"))
        except (ManagerError, OSError, sqlite3.Error) as exc:
            failed += 1
            rows.append(Review("", path.name, str(exc)))
    return IntakeBatch(tuple(items), Report(failed=failed, duplicates=duplicates, rows=tuple(rows)))


def inspect_intake(batch, catalog, known):
    matches = []
    for item in batch.items:
        result = identify(item.filename, catalog, known)
        if result.automatic and not item.explicit:
            result = Match(catalog.with_cover(result.automatic))
        matches.append((item, result))
    return matches


def finish_intake(manager, matches, report):
    automatic = explicit = pending = 0
    rows = list(report.rows)
    for item, match in matches:
        game_id = item.game_id
        options = match.options
        needs_review = False
        if item.explicit:
            explicit += 1
            outcome = f"已按指定归入「{item.name}」"
            if match.automatic and item.appid != match.automatic.appid and (
                    item.appid or manager.identity.owner(match.automatic.appid) not in (None, item.game_id)):
                outcome += f"。包名指向「{match.automatic.name}」，已保留指定归属。"
                needs_review = True
                options = (SearchHit(match.automatic.appid, match.automatic.name),)
        elif match.automatic:
            try:
                game_id = manager.resolve_intake(game_id, item.package_id, item.name, match.automatic)
                outcome = f"已自动归入「{manager.game_name(game_id)}」"
                automatic += 1
            except ManagerError as exc:
                outcome = str(exc)
                needs_review = True
                options = (SearchHit(match.automatic.appid, match.automatic.name),)
        else:
            outcome = f"已保管至「{item.name}」。{match.reason}"
            needs_review = True
        pending += int(needs_review and not item.explicit)
        rows.append(Review(game_id, item.filename, outcome, options, item.package_id, needs_review))
    return Report(automatic, explicit, pending, report.failed, report.duplicates, tuple(rows))


def inspect_history(games, catalog, known):
    records = []
    for game in games:
        names = [game["name"], *(item.get("original_name") or item["name"] for item in game["packages"])]
        matches = [identify(name, catalog, known) for name in dict.fromkeys(names)]
        reliable = {match.automatic.appid: match.automatic for match in matches if match.automatic}
        options = list(dict.fromkeys([*(option for match in matches for option in match.options),
                                      *(SearchHit(item.appid, item.name) for item in reliable.values())]))
        primary = matches[0].automatic
        if len(reliable) == 1 and (primary or len(game["packages"]) == 1 and not matches[0].options):
            match = Match(next(iter(reliable.values())), tuple(options))
        else:
            reason = ("多个游戏身份，需手动确认。" if reliable or options else matches[0].reason)
            match = Match(options=tuple(options), reason=reason)
        records.append((game, match))
    frequency = Counter(match.automatic.appid for _, match in records if match.automatic)
    contested = {option.appid for _, match in records if not match.automatic for option in match.options}
    return [(game, Match(catalog.with_cover(match.automatic), match.options)
             if match.automatic and frequency[match.automatic.appid] == 1
             and match.automatic.appid not in known and match.automatic.appid not in contested else
             Match(options=match.options, reason="同一 AppID 可能对应多个本地游戏，请确认关联或合并。")
             if match.automatic else match) for game, match in records]


def finish_history(manager, records):
    automatic = 0
    rows = []
    for game, match in records:
        pending = True
        result = match.reason
        if match.automatic:
            try:
                package_ids = {item["id"] for item in game["packages"]}
                manager.complete_steam_history(game["id"], game["name"], package_ids, match.automatic)
                automatic += 1
                pending = False
                result = f"已补全「{match.automatic.name}」"
            except ManagerError as exc:
                result = str(exc)
        rows.append(Review(game["id"], game["name"], result, match.options, pending=pending))
    return Report(automatic=automatic, pending=len(rows) - automatic, rows=tuple(rows), history=True)
