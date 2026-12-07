from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from urllib.error import HTTPError, URLError
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PySide6.QtCore import QByteArray, QBuffer, QIODevice
from PySide6.QtGui import QImage

from resourcemgr import migration
from resourcemgr.cover_cache import CoverCache
from resourcemgr.filesystem import ManagerError
from resourcemgr.game_matcher import FilenameHint, identify, lookup_candidates, manual_search, parse_filename
from resourcemgr.service import Manager
from resourcemgr.steam_association import (
    finish_history, finish_intake, inspect_history, inspect_intake, stage_intake,
)
from resourcemgr.steam_metadata import (
    APPINFO_HOST, STORE, STORE_REGIONS, MetadataUnavailable, SearchHit, SteamCatalog, SteamGame, allowed_url,
    metadata_request,
)


WONDERS = SteamGame(1669000, "奇迹时代4", "Age of Wonders 4")
CYBER = SteamGame(1091500, "赛博朋克 2077", "Cyberpunk 2077")
ELDEN = SteamGame(1245620, "艾尔登法环", "ELDEN RING")
DLC = SteamGame(3976890, "", "Age of Wonders 4: Thrones of Blood", "dlc")


class Catalog:
    def __init__(self):
        self.games = {game.appid: game for game in (WONDERS, CYBER, ELDEN, DLC)}
        self.hits = {name.casefold(): [SearchHit(game.appid, name)] for game in self.games.values()
                     for name in (game.zh_name, game.en_name) if name}
        self.offline = False

    def detail(self, appid, **_options):
        if self.offline:
            raise MetadataUnavailable("模拟 Steam 查询超时")
        return self.games.get(appid)

    def search(self, query, **_options):
        if self.offline:
            raise MetadataUnavailable("模拟 Steam 查询超时")
        return self.hits.get(query.casefold(), [])

    def with_cover(self, game):
        return game


class MatchingTest(unittest.TestCase):
    def test_explicit_id_non_game_and_numeric_names(self):
        for filename, hint in (
            ("ManifestHub3-1669000.zip", FilenameHint(1669000)),
            ("manifesthub_App_1424800.zip", FilenameHint(1424800)),
            ("manifesthub_App_1424800_1424800.zip", FilenameHint(1424800)),
            ("manifesthub_Marvels_Spider-Man_2_2651280.zip", FilenameHint(2651280, "Marvels Spider Man 2")),
            ("manifesthub_Civilization_V_2651280.zip", FilenameHint(2651280, "Civilization V")),
            ("manifesthub_Warhammer_40000.zip", FilenameHint(name="Warhammer 40000")),
            ("appid_1424800.zip", FilenameHint(1424800)),
            ("manifesthub_App_1424800_1842810.zip", FilenameHint()),
            ("manifesthub_Title_Depot_1424800.zip", FilenameHint()),
            ("manifesthub_Title_Manifest_1424800.zip", FilenameHint()),
            ("manifesthub_Title_v1424800.zip", FilenameHint()),
            ("AppID_1669000_Age_of_Wonders_4_T9.zip", FilenameHint(1669000, "Age of Wonders 4")),
            ("Cyberpunk_2077_T9.zip", FilenameHint(name="Cyberpunk 2077")),
            ("Age_of_Wonders_4_T9.zip", FilenameHint(name="Age of Wonders 4")),
            ("三国志14.zip", FilenameHint(name="三国志14")),
            ("1669000.zip", FilenameHint()),
            ("Title_Depot-1669000.zip", FilenameHint()),
            ("Manifest-1669000.zip", FilenameHint()),
        ):
            with self.subTest(filename=filename):
                self.assertEqual(parse_filename(filename), hint)
        catalog = Catalog()
        self.assertEqual(identify("ManifestHub3-1669000.zip", catalog).automatic, WONDERS)
        self.assertEqual(identify("Age_of_Wonders_4_T9.zip", catalog).automatic, WONDERS)
        self.assertIsNone(identify("ManifestHub3-3976890.zip", catalog).automatic)
        self.assertIsNone(identify("Title_Depot-1669000.zip", catalog).automatic)
        self.assertIsNone(identify("manifesthub_Cyberpunk_2077_1669000.zip", catalog).automatic)

    def test_alternatives_and_conflicting_id_require_confirmation(self):
        catalog = Catalog()
        conflict = identify("AppID_1669000_Cyberpunk_2077.zip", catalog)
        self.assertIsNone(conflict.automatic)
        self.assertEqual({hit.appid for hit in conflict.options}, {WONDERS.appid, CYBER.appid})
        catalog.hits["age of wonders 4"].append(SearchHit(900, "AGE OF WONDERS 4"))
        self.assertIsNone(identify("Age_of_Wonders_4.zip", catalog).automatic)
        catalog.hits["cyberpunk"] = [SearchHit(CYBER.appid, CYBER.en_name)]
        self.assertIsNone(identify("Cyberpunk.zip", catalog).automatic)

    def test_store_result_verification_localization_and_session_cache(self):
        catalog = SteamCatalog(None)

        def reply(endpoint, **params):
            if endpoint == "storesearch/":
                self.assertEqual(params["term"], "赛博朋克")
                return {"items": [{"id": CYBER.appid, "name": CYBER.zh_name, "type": "app"}]}
            return {str(CYBER.appid): {"success": True, "data": {
                "steam_appid": CYBER.appid, "type": "game",
                "name": CYBER.zh_name if params["l"] == "schinese" else CYBER.en_name,
            }}}

        with patch.object(catalog, "_json", side_effect=reply) as request:
            game = replace(CYBER, source="Steam Store (CN)")
            self.assertEqual(manual_search("赛博朋克", catalog), [game])
            self.assertEqual(manual_search(str(CYBER.appid), catalog), [game])
            self.assertEqual(request.call_count, 3)
        self.assertFalse(allowed_url("https://steamstatic.com.attacker.invalid/steam/apps/1/a.jpg", image=True))
        self.assertFalse(allowed_url("file:///C:/payload"))

    def test_region_retry_only_for_no_hit_and_cache_for_both_lookup_types(self):
        catalog = SteamCatalog(None)
        appid = CYBER.appid

        def reply(endpoint, **params):
            region = params["cc"]
            if endpoint == "storesearch/":
                return {"items": [{"type": "bundle", "id": appid, "name": "Bundle"},
                                  {"type": "app", "id": appid, "name": CYBER.en_name}]} if region == "hk" else {}
            if region == "cn":
                return {str(appid): {"success": False}}
            return {str(appid): {"success": True, "data": {
                "steam_appid": appid, "type": "game",
                "name": CYBER.zh_name if params["l"] == "schinese" else CYBER.en_name,
            }}}

        with patch.object(catalog, "_json", side_effect=reply) as queried:
            [game] = manual_search(CYBER.en_name, catalog)
            self.assertEqual(game.source, "Steam Store (HK)")
            self.assertEqual(game.en_name, CYBER.en_name)
            self.assertEqual(catalog.detail(appid), game)
            self.assertEqual([call.kwargs["cc"] for call in queried.call_args_list],
                             ["cn", "hk", "cn", "hk", "hk"])

    def test_appinfo_verification_and_no_negative_cache(self):
        catalog = SteamCatalog(None)
        appid = CYBER.appid
        valid = {"status": "success", "data": {str(appid): {
            "appid": str(appid), "common": {"type": "Game", "name": CYBER.en_name,
                                           "name_localized": {"schinese": CYBER.zh_name},
                                           "header_image": {"english": "header.jpg"}},
        }}}
        empty = {"status": "success", "data": {}}
        with (patch.object(catalog, "_json", return_value={str(appid): {"success": False}}) as queried,
              patch.object(catalog, "_decode", side_effect=[empty, valid]) as fetched):
            with self.assertRaisesRegex(MetadataUnavailable, "商店地区未返回"):
                catalog.detail(appid)
            game = catalog.detail(appid)
            self.assertEqual(game, catalog.detail(appid))
            self.assertEqual(queried.call_count, 2 * len(STORE_REGIONS))
            self.assertEqual(fetched.call_count, 2)
            self.assertEqual(game.name, CYBER.zh_name)
            self.assertEqual(game.app_type, "game")
            self.assertIn("AppInfo", game.source)
            self.assertTrue(allowed_url(game.cover_url, image=True))
        valid["data"][str(appid)]["common"]["gameid"] = "42"
        with patch.object(catalog, "_decode", return_value=valid):
            with self.assertRaisesRegex(MetadataUnavailable, "无法核验"):
                catalog._appinfo(appid)
        self.assertEqual(manual_search(str(appid), Catalog(), known={appid: game}), [game])
        self.assertFalse(allowed_url(f"https://{APPINFO_HOST}/v1/info/{appid}/other"))

    def test_rate_limit_timeout_and_cancellation_do_not_walk_remaining_regions(self):
        store = f"{STORE}/api/appdetails"
        alt = f"https://{APPINFO_HOST}/v1/info/42"
        catalog = SteamCatalog(None)
        limited = HTTPError(store, 429, "Too many requests", {"Retry-After": "60"}, None)
        with patch.object(catalog.opener, "open", side_effect=limited) as fetched:
            with self.assertRaisesRegex(MetadataUnavailable, "429"):
                catalog.search("No matches")
            with self.assertRaisesRegex(MetadataUnavailable, "受限"):
                catalog.search("Another title")
            self.assertEqual(fetched.call_count, 1)
            self.assertNotIn(APPINFO_HOST, catalog.cooldown)
        cancel = Event()

        def no_detail(*_args, **_kwargs):
            cancel.set()
            return {}

        with (metadata_request(cancel), patch.object(catalog, "_json", side_effect=no_detail) as queried,
              patch.object(catalog, "_appinfo") as alternate):
            with self.assertRaisesRegex(MetadataUnavailable, "取消"):
                catalog.detail(42)
            # _json is replaced here, so cancellation is verified at the regional boundary as well.
            self.assertEqual(queried.call_count, 1)
            alternate.assert_not_called()
        with patch.object(catalog.opener, "open", side_effect=URLError("timeout")) as fetched:
            with self.assertRaisesRegex(MetadataUnavailable, "网络查询失败"):
                catalog._read(alt)
            self.assertEqual(fetched.call_count, 2)
            self.assertIn(APPINFO_HOST, catalog.cooldown)

    def test_partial_candidate_results_and_missing_cover(self):
        catalog = SteamCatalog(object())
        game = replace(CYBER, cover_url=f"https://shared.akamai.steamstatic.com/steam/apps/{CYBER.appid}/header.jpg")
        with patch.object(catalog, "covers") as covers:
            covers.store.side_effect = ValueError("bad image")
            with patch.object(catalog, "detail", side_effect=[MetadataUnavailable("服务暂不可用"), game]):
                [found] = lookup_candidates((42, CYBER.appid), catalog)
        self.assertEqual(found.appid, CYBER.appid)
        self.assertEqual(found.app_type, "game")
        self.assertIn("封面暂不可用", found.diagnostic)

    def test_cover_download_cache_reuse_and_offline_read(self):
        with TemporaryDirectory(dir=Path("build").resolve()) as root:
            covers = CoverCache(Path(root))
            source = QImage(460, 214, QImage.Format.Format_RGB32)
            source.fill(0xff5a6b7d)
            buffer = QBuffer()
            buffer.setData(QByteArray())
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            self.assertTrue(source.save(buffer, "JPEG"))
            game = SteamGame(1669000, en_name="Age of Wonders 4",
                             cover_url="https://shared.akamai.steamstatic.com/steam/apps/1669000/header.jpg")
            with patch.object(SteamCatalog, "_read", return_value=bytes(buffer.data())) as download:
                cached = SteamCatalog(covers).with_cover(game)
                self.assertEqual(SteamCatalog(covers).with_cover(game), cached)
                download.assert_called_once_with(game.cover_url, image=True)
            saved = QImage(CoverCache(Path(root)).path(cached.cover_ref))
            self.assertEqual((saved.width(), saved.height()), (240, 112))
            self.assertFalse(covers.path("../manager.sqlite3"))


class AssociationTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="steam-metadata-", dir=Path("build").resolve())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.catalog = Catalog()
        self.open_manager()
        self.lua = self.root / "lua"
        self.manager.save_settings({"A": str(self.lua), "B": str(self.root / "manifest"), "C": ""})

    def open_manager(self):
        self.manager = Manager(self.data)
        self.addCleanup(self.manager.close)

    def archive(self, filename, content=None):
        path = self.root / filename
        with ZipFile(path, "w") as archive:
            archive.writestr("sample.lua", content if content is not None else filename.encode())
        return path

    def games(self):
        return {game["id"]: game for game in self.manager.dashboard()["games"]}

    def intake(self, paths, target=None, known=None):
        batch = stage_intake(self.manager, paths, target)
        matches = inspect_intake(batch, self.catalog, known or {})
        return finish_intake(self.manager, matches, batch.report)

    def test_batch_dedup_pending_and_deployment_isolation(self):
        first = self.archive("ManifestHub3-1669000.zip")
        alias = self.manager.import_resource(first, game_name="我的奇迹时代")
        game_id = alias.game_id
        self.manager.link_steam(game_id, WONDERS)
        self.manager.install_resource(alias.package_id)
        spare = self.manager.import_resource(self.archive("old-spare.zip"), game_id=game_id)
        self.manager.select_source(game_id, spare.package_id)
        paths = [self.archive(name) for name in (
            "Age_of_Wonders_4_T9.zip", "Cyberpunk_2077_T9.zip", "ELDEN_RING_T9.zip", "Unknown_Resource.zip",
        )]
        broken = self.root / "Broken.zip"
        broken.write_bytes(b"broken zip")
        report = self.intake([*paths, broken, first], known={WONDERS.appid: WONDERS})
        self.assertEqual((report.automatic, report.pending, report.failed, report.duplicates), (3, 1, 1, 1))
        games = self.games()
        self.assertEqual(len(games), 4)
        self.assertEqual(len(games[game_id]["packages"]), 3)
        self.assertEqual(games[game_id]["active_package_id"], alias.package_id)
        self.assertEqual(games[game_id]["selected_package_id"], spare.package_id)
        self.assertEqual(games[game_id]["display_name"], "我的奇迹时代")
        for name in paths:
            self.assertIn(sha256(name.read_bytes()).hexdigest(),
                          {item["archive_digest"] for game in games.values() for item in game["packages"]})
        self.assertEqual((self.lua / "sample.lua").read_bytes(), first.name.encode())

    def test_spare_zip_ignores_colliding_extras_and_keeps_current_source(self):
        first = self.archive("ManifestHub3-1669000.zip", b"current lua")
        self.assertEqual(self.intake([first]).automatic, 1)
        game, = self.games().values()
        current = game["selected_package_id"]
        self.manager.install_resource(current)

        spare = self.root / "AppID-1669000.zip"
        with ZipFile(spare, "w") as archive:
            archive.writestr("README.txt", b"first readme")
            with self.assertWarnsRegex(UserWarning, "Duplicate name"):
                archive.writestr("README.txt", b"second readme")
            archive.writestr("Readme.txt", b"third readme")
            archive.writestr("Images/cover.png", b"first cover")
            archive.writestr("images/COVER.PNG", b"second cover")
            archive.writestr("IMAGES/sample.LUA", b"spare lua")
            archive.writestr("data/spare.MANIFEST", b"spare manifest")

        original = spare.read_bytes()
        report = self.intake([spare])
        self.assertEqual((report.automatic, report.failed), (1, 0))
        self.manager.close()
        self.open_manager()

        saved_game, = self.games().values()
        self.assertEqual((saved_game["id"], saved_game["appid"]), (game["id"], WONDERS.appid))
        self.assertEqual(saved_game["selected_package_id"], current)
        self.assertEqual(saved_game["active_package_id"], current)
        self.assertEqual(len(saved_game["packages"]), 2)
        self.assertEqual((self.lua / "sample.lua").read_bytes(), b"current lua")
        self.assertFalse((self.root / "manifest").exists())

        saved_spare, = [package for package in saved_game["packages"] if package["id"] != current]
        stored = self.data / saved_spare["archive_path"]
        self.assertEqual(stored.read_bytes(), original)
        self.assertEqual(spare.read_bytes(), original)
        cache = self.manager.cache / saved_spare["id"]
        self.assertCountEqual([path.read_bytes() for path in cache.iterdir()], [b"spare lua", b"spare manifest"])

    def test_inferred_metadata_preserves_explicit_or_modified_destination(self):
        first = self.manager.import_resource(self.archive("first.zip"), game_name="既有游戏")
        self.manager.link_steam(first.game_id, CYBER)
        report = self.intake([self.archive("ManifestHub3-1669000.zip")], target=first.game_id)
        self.assertEqual(report.explicit, 1)
        self.assertTrue(report.rows[0].pending)
        self.assertIn("保留指定归属", report.rows[0].result)
        self.assertEqual(len(self.games()[first.game_id]["packages"]), 2)
        staged = stage_intake(self.manager, [self.archive("ELDEN_RING_T9.zip")], None)
        self.manager.rename_game(staged.items[0].game_id, "用户修改的游戏")
        result = finish_intake(self.manager, inspect_intake(staged, self.catalog, {}), staged.report)
        self.assertEqual(result.pending, 1)
        self.assertNotIn("appid", self.games()[staged.items[0].game_id])

    def test_offline_intake_commits_and_local_operations_succeed(self):
        path = self.archive("Offline.zip")
        self.catalog.offline = True
        batch = stage_intake(self.manager, [path], None)
        item, = batch.items
        original = self.games()[item.game_id]["packages"][0]
        path.unlink()
        self.manager.install_resource(item.package_id)
        report = finish_intake(self.manager, inspect_intake(batch, self.catalog, {}), batch.report)
        self.assertIn("超时", report.rows[0].result)
        self.assertTrue((self.data / original["archive_path"]).is_file())
        self.assertTrue((self.lua / "sample.lua").is_file())

    def test_manual_link_merge_and_optional_official_name(self):
        first = self.manager.import_resource(self.archive("one.zip"), game_name="我的自定义名")
        second = self.manager.import_resource(self.archive("two.zip"), game_name="本地候选")
        self.manager.link_steam(first.game_id, WONDERS)
        self.assertEqual(self.games()[first.game_id]["display_name"], "我的自定义名")
        self.manager.use_official_name(first.game_id)
        self.assertEqual(self.games()[first.game_id]["display_name"], WONDERS.name)
        self.manager.rename_game(first.game_id, "保留的别名")
        with self.assertRaisesRegex(ManagerError, "已关联"):
            self.manager.link_steam(second.game_id, WONDERS)
        self.assertIn(second.game_id, self.games())
        self.manager.merge_games([first.game_id, second.game_id], first.game_id, steam=WONDERS)
        self.assertEqual(len(self.games()[first.game_id]["packages"]), 2)
        self.assertEqual(self.games()[first.game_id]["display_name"], "保留的别名")
        self.manager.link_steam(first.game_id, ELDEN)
        self.open_after_close()
        self.assertEqual(self.games()[first.game_id]["appid"], ELDEN.appid)

    def open_after_close(self):
        self.manager.close()
        self.open_manager()

    def test_historical_fill_consensus_and_no_unconfirmed_merge(self):
        first = self.manager.import_resource(self.archive("ManifestHub3-1669000.zip"), game_name="已有中文名称")
        self.manager.import_resource(self.archive("Age_of_Wonders_4_T9.zip"), game_name="Age of Wonders 4")
        recognized = self.manager.import_resource(self.archive("Cyberpunk_2077_T9.zip"), game_name="赛博朋克 2077")
        self.manager.install_resource(recognized.package_id)
        conflict = self.manager.import_resource(self.archive("AppID-1245620.zip"), game_name="ELDEN RING")
        self.manager.import_resource(self.archive("AppID-1091500.zip"), game_id=conflict.game_id)
        before = self.games()
        report = finish_history(self.manager, inspect_history(list(before.values()), self.catalog, {}))
        self.assertEqual((report.automatic, report.pending), (0, 4))
        self.assertEqual(set(before), set(self.games()))
        self.assertNotIn("appid", self.games()[first.game_id])
        self.assertNotIn("appid", self.games()[conflict.game_id])
        verified = inspect_history([before[recognized.game_id]], self.catalog, {})
        self.assertEqual(finish_history(self.manager, verified).automatic, 1)
        self.assertEqual(self.games()[recognized.game_id]["active_package_id"], recognized.package_id)

    def test_v6_migration_rollback_backup_and_intact_deployment(self):
        first = self.manager.import_resource(self.archive("one.zip"), game_name="保留用户名称")
        self.manager.install_resource(first.package_id)
        self.manager.save_theme("dark")
        before = self.manager.dashboard()
        self.manager.close()
        database = self.data / "manager.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            db.executescript("DROP TABLE game_steam; PRAGMA user_version=6;")
            names = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            original = {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name, in names}
        with patch.object(migration, "IDENTITY_SCHEMA", "INVALID SQL"):
            with self.assertRaisesRegex(ManagerError, "数据库升级失败"):
                Manager(self.data)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(migration.version(db), 6)
        self.open_manager()
        self.assertEqual(self.manager.dashboard(), before)
        self.assertEqual(set(original), {name for name, in names})
        for name, values in original.items():
            self.assertEqual([tuple(row) for row in self.manager.db.execute(f"SELECT * FROM {name} ORDER BY rowid")],
                             values)
        self.assertEqual(len(list(self.data.glob("manager.pre-v7-*.sqlite3"))), 2)
        self.open_after_close()
        self.assertEqual(migration.version(self.manager.db), migration.VERSION)
        self.assertEqual(self.manager.dashboard(), before)
