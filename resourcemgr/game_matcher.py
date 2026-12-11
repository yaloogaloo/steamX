"""Conservative recognition from the basename of a collected ZIP."""

from dataclasses import dataclass
import re
from unicodedata import normalize

from .steam_metadata import MAX_APPID, MetadataUnavailable, SearchHit, SteamGame


MANIFESTHUB = re.compile(r"^manifesthub[0-9]*[ _-]+", re.I | re.ASCII)
EXPLICIT = re.compile(r"^(?:manifesthub[0-9]*[ _-]+(?:app(?:id)?[ _-]+)?|appid[ _-]*)"
                      r"([0-9]{1,10})(?:[ _-]+(.+))?$", re.I | re.ASCII)
NAMED_SUFFIX = re.compile(r"^(.+?)[ _-]+([0-9]{6,10})$", re.ASCII)
SUFFIX = re.compile(r"(?:[ _-]+(?:t[0-9]+|zip|steam))+$", re.I | re.ASCII)
FOREIGN_ID = re.compile(r"(?:^|[ _-])(?:(?:depot|manifest|version|ver)[ _-]*|v)[0-9]+", re.I | re.ASCII)


@dataclass(frozen=True)
class FilenameHint:
    appid: int | None = None
    name: str = ""


@dataclass(frozen=True)
class Match:
    automatic: SteamGame | None = None
    options: tuple[SearchHit, ...] = ()
    reason: str = ""


def normalized_name(value):
    return "".join(c for c in normalize("NFKC", value).casefold() if c.isalnum() or c in "+&")


def parse_filename(filename):
    stem = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.casefold().endswith(".zip"):
        stem = stem[:-4]
    stem = SUFFIX.sub("", stem).strip(" _-")
    if FOREIGN_ID.search(stem):
        return FilenameHint()
    match = EXPLICIT.fullmatch(stem)
    candidate = int(match[1]) if match else None
    if match:
        name = match[2] or ""
        if name.isascii() and name.isdecimal():
            if int(name) != candidate:
                return FilenameHint()
            name = ""
        if name and not any(char.isalpha() for char in name):
            return FilenameHint()
    else:
        name = MANIFESTHUB.sub("", stem)
        if name != stem and (suffix := NAMED_SUFFIX.fullmatch(name)):
            name, candidate = suffix[1], int(suffix[2])
            if not any(char.isalpha() for char in name):
                return FilenameHint()
    name = re.sub(r"[ _-]+", " ", name).strip()
    if not any(char.isalpha() for char in name):
        name = ""
    return FilenameHint(candidate if candidate and candidate <= MAX_APPID else None, name)


def identify(filename, catalog, known=None):
    hint = parse_filename(filename)
    options = []
    try:
        if hint.appid:
            game = (known or {}).get(hint.appid) or catalog.detail(hint.appid)
            if not game or game.app_type != "game":
                return Match(reason="候选 AppID 未验证为游戏本体。")
            if not hint.name:
                return Match(game)
            options.append(SearchHit(game.appid, game.name))
            names = {normalized_name(game.zh_name), normalized_name(game.en_name)}
            if normalized_name(hint.name) not in names:
                alternatives = catalog.search(hint.name)
                return Match(options=tuple(dict.fromkeys(options + alternatives)), reason="AppID 与包名不一致。")
            return Match(game)
        if hint.name:
            hits = catalog.search(hint.name)
            exact = {hit.appid: hit for hit in hits if normalized_name(hit.name) == normalized_name(hint.name)}
            if len(exact) == 1:
                appid = next(iter(exact))
                game = (known or {}).get(appid) or catalog.detail(appid)
                if game and game.app_type == "game":
                    return Match(game)
            return Match(options=tuple(hits), reason="有待确认的搜索结果。" if hits else "未找到匹配游戏。")
        return Match(reason="包名缺少可验证的游戏标识。")
    except MetadataUnavailable as exc:
        if exc.kind == "cancelled":
            raise
        if not hint.appid and hint.name:
            exact = [game for game in (known or {}).values() if normalized_name(hint.name) in
                     (normalized_name(game.zh_name), normalized_name(game.en_name))]
            if len(exact) == 1:
                return Match(exact[0])
        return Match(options=tuple(options), reason=str(exc))


def lookup_candidates(candidates, catalog, *, refresh=False, known=None):
    results, failures = [], []
    for appid in dict.fromkeys(candidates):
        try:
            game = (known or {}).get(appid) if not refresh else None
            game = game or catalog.detail(appid, refresh=refresh)
            if game:
                results.append(catalog.with_cover(game) if game.app_type == "game" else game)
        except MetadataUnavailable as exc:
            if exc.kind == "cancelled":
                raise
            failures.append(exc)
    if not results and failures:
        raise failures[0]
    return results


def manual_search(query, catalog, *, refresh=False, known=None):
    query = query.strip()[:160]
    if not query:
        return []
    if query.isascii() and query.isdecimal():
        appid = int(query)
        if not 0 < appid <= MAX_APPID:
            raise MetadataUnavailable("请输入有效范围内的 Steam AppID。", kind="invalid")
        candidates = [appid]
    else:
        hits = catalog.search(query, refresh=refresh)
        candidates = list(dict.fromkeys(hit.appid for hit in hits))[:8]
    return lookup_candidates(candidates, catalog, refresh=refresh, known=known)
