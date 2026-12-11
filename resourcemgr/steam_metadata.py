"""Public Steam game metadata, independent of purchase and deployment state."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
import json
import re
from threading import Event
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .filesystem import ManagerError


STORE = "https://store.steampowered.com"
APPINFO_HOST = "api.steamcmd.net"
STORE_REGIONS = ("cn", "hk", "jp", "us")
MAX_APPID = 2**32 - 1
_REQUEST_CANCEL = ContextVar("steam_metadata_cancel", default=None)


class MetadataUnavailable(ManagerError):
    def __init__(self, message, *, kind="service"):
        super().__init__(message)
        self.kind = kind


@contextmanager
def metadata_request(cancel):
    token = _REQUEST_CANCEL.set(cancel)
    try:
        yield
    finally:
        _REQUEST_CANCEL.reset(token)


def allowed_url(url, *, image=False):
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname or "", parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or port not in (None, 443) or parsed.username is not None:
        return False
    if image:
        return host.endswith(".steamstatic.com") and parsed.path.startswith((
            "/steam/apps/", "/store_item_assets/steam/apps/",
        ))
    if host == APPINFO_HOST:
        return not parsed.query and bool(re.fullmatch(r"/v1/info/[0-9]{1,10}", parsed.path))
    return host == "store.steampowered.com"


class StoreRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        image = allowed_url(req.full_url, image=True)
        if not allowed_url(newurl, image=image) or (
            not image and urlsplit(newurl).hostname != urlsplit(req.full_url).hostname
        ):
            raise MetadataUnavailable("元数据服务返回了不受信任的跳转。", kind="invalid")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class SteamGame:
    appid: int
    zh_name: str = ""
    en_name: str = ""
    app_type: str = "game"
    cover_url: str = ""
    cover_ref: str = ""
    source: str = "Steam Store"
    diagnostic: str = ""

    @property
    def name(self):
        return self.zh_name or self.en_name


@dataclass(frozen=True)
class SearchHit:
    appid: int
    name: str


def clean_text(value):
    return value.strip() if isinstance(value, str) else ""


def retry_after(headers):
    value = headers.get("Retry-After", "") if headers else ""
    if len(value) <= 10 and value.isdecimal():
        return max(1, min(3600, int(value)))
    if value:
        try:
            return max(1, min(3600, parsedate_to_datetime(value).timestamp() - time()))
        except (ValueError, OverflowError, OSError):
            pass
    return 30


class SteamCatalog:
    def __init__(self, covers):
        self.covers = covers
        self.opener = build_opener(StoreRedirect())
        self.details = {}
        self.queries = {}
        self.cooldown = {}
        self.stop = Event()

    def cancel(self):
        self.stop.set()

    def _check_cancel(self):
        cancel = _REQUEST_CANCEL.get()
        if self.stop.is_set() or (cancel is not None and cancel.is_set()):
            raise MetadataUnavailable("Steam 在线查询已取消。", kind="cancelled")

    def _read(self, url, *, image=False):
        self._check_cancel()
        if not allowed_url(url, image=image):
            raise MetadataUnavailable("Steam 查询地址无效。", kind="invalid")
        host = urlsplit(url).hostname
        title = ("Steam 封面" if image else "Steam AppInfo" if host == APPINFO_HOST else "Steam 商店")
        if not image and host in self.cooldown:
            until, kind = self.cooldown[host]
            if monotonic() < until:
                if kind == "limited":
                    raise MetadataUnavailable(f"{title} 请求受限，请稍后重试。", kind=kind)
                raise MetadataUnavailable(f"{title} 网络暂不可用，请稍后重试。", kind=kind)
        for attempt in range(2):
            self._check_cancel()
            try:
                request = Request(url, headers={"User-Agent": "steamX/0.5.4"})
                with self.opener.open(request, timeout=4) as response:
                    result = response.read(5 * 1024 * 1024 + 1)
                self._check_cancel()
                if len(result) > 5 * 1024 * 1024:
                    raise MetadataUnavailable(f"{title} 返回的数据过大。", kind="invalid")
                return result
            except HTTPError as exc:
                self._check_cancel()
                if exc.code == 429:
                    if not image:
                        self.cooldown[host] = (monotonic() + retry_after(exc.headers), "limited")
                    raise MetadataUnavailable(f"{title} 请求过多（HTTP 429），请稍后重试。", kind="limited") from exc
                if exc.code < 500 or attempt:
                    raise MetadataUnavailable(f"{title} 暂不可用（HTTP {exc.code}）。") from exc
            except (OSError, URLError) as exc:
                self._check_cancel()
                if attempt:
                    if not image:
                        self.cooldown[host] = (monotonic() + 15, "network")
                    raise MetadataUnavailable(f"{title} 网络查询失败或超时。", kind="network") from exc
            cancel = _REQUEST_CANCEL.get()
            (cancel if cancel is not None else self.stop).wait(0.25)

    def _decode(self, url):
        raw = self._read(url)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise MetadataUnavailable("元数据服务返回了无法解析的数据。", kind="invalid") from exc
        if not isinstance(value, dict):
            raise MetadataUnavailable("元数据服务返回了未知的数据结构。", kind="invalid")
        return value

    def _json(self, endpoint, **parameters):
        return self._decode(f"{STORE}/api/{endpoint}?{urlencode(parameters)}")

    def _store_detail(self, appid, region, language):
        payload = self._json("appdetails", appids=appid, filters="basic", cc=region, l=language)
        record = payload.get(str(appid))
        if record is None or isinstance(record, dict) and record.get("success") is False:
            return None
        if not isinstance(record, dict) or record.get("success") is not True:
            raise MetadataUnavailable("Steam 商店返回了未知的详情结构。", kind="invalid")
        data = record.get("data")
        if not data:
            return None
        if (not isinstance(data, dict) or data.get("steam_appid") != appid
                or not clean_text(data.get("name")) or not clean_text(data.get("type"))):
            raise MetadataUnavailable("Steam 商店返回的 AppID、名称或应用类型无法核验。", kind="invalid")
        return data

    def _appinfo(self, appid):
        payload = self._decode(f"https://{APPINFO_HOST}/v1/info/{appid}")
        table = payload.get("data")
        if payload.get("status") != "success" or not isinstance(table, dict):
            raise MetadataUnavailable("Steam AppInfo 服务返回了未知的数据结构。", kind="invalid")
        record = table.get(str(appid))
        if not record:
            return None
        common = record.get("common") if isinstance(record, dict) else None
        if not isinstance(common, dict):
            raise MetadataUnavailable("Steam AppInfo 未返回可核验的应用资料。", kind="invalid")
        identifiers = [value for value in (record.get("appid"), common.get("gameid")) if value is not None]
        app_type, name = clean_text(common.get("type")).casefold(), clean_text(common.get("name"))
        if not identifiers or any(str(value) != str(appid) for value in identifiers) or not app_type or not name:
            raise MetadataUnavailable("Steam AppInfo 返回的 AppID、名称或应用类型无法核验。", kind="invalid")
        localized = common.get("name_localized")
        chinese = clean_text(localized.get("schinese")) if isinstance(localized, dict) else ""
        images = common.get("header_image")
        asset = (images.get("schinese") or images.get("english")) if isinstance(images, dict) else None
        cover = (f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/{asset}"
                 if isinstance(asset, str) and re.fullmatch(r"[A-Za-z0-9_-]+[.](?:jpg|png)", asset) else "")
        return SteamGame(appid, chinese, name, app_type, cover, source="Steam AppInfo (SteamCMD API)")

    def detail(self, appid, *, refresh=False):
        self._check_cancel()
        if type(appid) is not int or not 0 < appid <= MAX_APPID:
            return None
        if not refresh and appid in self.details:
            return self.details[appid]
        store_error = None
        for region in STORE_REGIONS:
            self._check_cancel()
            try:
                data = self._store_detail(appid, region, "schinese")
            except MetadataUnavailable as exc:
                if exc.kind == "cancelled":
                    raise
                store_error = exc
                break
            if data is None:
                continue
            app_type = data["type"].strip().casefold()
            localized = data["name"].strip()
            english = {}
            diagnostic = ""
            if app_type == "game":
                try:
                    translated = self._store_detail(appid, region, "english")
                    if translated and translated["type"].strip().casefold() == app_type:
                        english = translated
                    else:
                        diagnostic = "已核实 AppID，英文元数据暂不可用。"
                except MetadataUnavailable as exc:
                    if exc.kind == "cancelled":
                        raise
                    diagnostic = f"已核实 AppID，英文元数据暂不可用。{exc}"
            cover = next((url for row in (data, english) if (url := clean_text(row.get("header_image")))
                          and allowed_url(url, image=True)), "")
            result = SteamGame(appid, localized, clean_text(english.get("name")),
                               app_type, cover, source=f"Steam Store ({region.upper()})", diagnostic=diagnostic)
            self.details[appid] = result
            return result

        store_message = str(store_error) if store_error else "已查询的商店地区未返回游戏详情。"
        try:
            fallback = self._appinfo(appid)
        except MetadataUnavailable as exc:
            if exc.kind == "cancelled":
                raise
            raise MetadataUnavailable(f"{store_message}{exc}", kind=exc.kind) from exc
        if fallback is None:
            if store_error:
                raise store_error
            raise MetadataUnavailable("已查询的商店地区未返回游戏详情，Steam AppInfo 也未能核实此 AppID。",
                                      kind="region_empty")
        result = replace(fallback, diagnostic=f"{store_message}已通过 Steam AppInfo 核实 AppID。")
        self.details[appid] = result
        return result

    def search(self, query, *, refresh=False):
        self._check_cancel()
        key = query.casefold()
        if not refresh and key in self.queries:
            return self.queries[key]
        localized = any("\u3400" <= character <= "\u9fff" for character in query)
        language = "schinese" if localized else "english"
        for region in STORE_REGIONS:
            self._check_cancel()
            value = self._json("storesearch/", term=query, l=language, cc=region)
            rows = value.get("items", [])
            if not isinstance(rows, list):
                raise MetadataUnavailable("Steam 搜索返回了未知的数据结构。", kind="invalid")
            hits = {}
            for item in rows:
                if not isinstance(item, dict) or item.get("type") not in (None, "app"):
                    continue
                appid, name = item.get("id"), clean_text(item.get("name"))
                if type(appid) is int and 0 < appid <= MAX_APPID and name:
                    hits.setdefault(appid, SearchHit(appid, name))
            if hits:
                result = list(hits.values())
                self.queries[key] = result
                return result
        return []

    def with_cover(self, game):
        self._check_cancel()
        if self.covers is None:
            return game
        if not game.cover_url:
            return replace(game, diagnostic=f"{game.diagnostic}封面暂不可用。")
        try:
            path = self.covers.store(game, lambda: self._read(game.cover_url, image=True))
        except MetadataUnavailable as exc:
            if exc.kind == "cancelled":
                raise
            return replace(game, diagnostic=f"{game.diagnostic}封面暂不可用。")
        except (OSError, ValueError, ManagerError):
            return replace(game, diagnostic=f"{game.diagnostic}封面暂不可用。")
        return replace(game, cover_ref=path)
