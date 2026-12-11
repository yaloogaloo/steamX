from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from urllib.error import HTTPError
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from resourcemgr.data_location import choose_location, open_library, record_location, relocate
from resourcemgr.filesystem import ManagerError, UnsafePath, target_path
from resourcemgr.save_backup import SaveConflict, backup_batch, validate_bundle
from resourcemgr.save_manifest import INDEX_VERSION, SaveManifest, index_manifest
from resourcemgr.save_paths import (
    UNTAGGED_FILE_SOURCE, Discovery, SavePath, discovery_state, review_discovery,
)
from resourcemgr.service import Manager
from resourcemgr.steam_metadata import SteamGame
from resourcemgr.steam_process import RUNNING, STOPPED, UNKNOWN
from tests.legacy_save_paths import WindowsSavePaths


SAMPLE = b"""---
Demo:
  steam: {id: 500}
  id: {steamExtra: [501]}
  files:
    <winDocuments>/Demo/Slots/*: {tags: [save], when: [{os: windows}]}
    <root>/userdata/<storeUserId>/<appid>/remote: {tags: [save]}
    <winAppData>/Demo/<storeUserId>: {tags: [save], when: [{store: steam}]}
    <base>/Saves: {tags: [save]}
    <home>/Saved Games/Demo: {tags: [save]}
    <home>/AppData/LocalLow/Demo: {tags: [save]}
    <winProgramData>/Demo: {tags: [save]}
    <home>/logs: {tags: [config]}
    <home>/screenshots: {tags: [save, config]}
    <home>/linux: {tags: [save], when: [{os: linux}]}
  registry:
    HKEY_CURRENT_USER/Demo: {tags: [save]}
  launch:
    <base>/Demo.exe: [{when: [{os: windows, store: steam}]}]
"""


def stopped(_appid):
    return STOPPED


class GameSaveTest(unittest.TestCase):
    def setUp(self):
        build = Path("build").resolve()
        build.mkdir(exist_ok=True)
        self.temporary = TemporaryDirectory(prefix="save-stage008-", dir=build)
        self.addCleanup(self.temporary.cleanup)
        self.temp = Path(self.temporary.name)
        self.data = self.temp / "data"
        self.manager = None
        self.open_manager()
        self.addCleanup(self.close_manager)

    def close_manager(self):
        if self.manager:
            self.manager.close()
            self.manager = None

    def open_manager(self):
        self.manager = Manager(self.data)
        self.saves = self.manager.saves

    def archive(self, name, content):
        archive = self.temp / f"{name}.zip"
        with ZipFile(archive, "w") as output:
            output.writestr("script.lua", content)
        return archive

    def game(self, name, appid=None, existing=None):
        path = self.archive(name, name.encode())
        result = self.manager.import_resource(path, game_id=existing, game_name=None if existing else name)
        if appid:
            self.manager.link_steam(result.game_id, SteamGame(appid, en_name=name))
        return result

    def save(self, game_id, folder, content=b"actual progress", account=""):
        root = self.temp / folder
        root.mkdir(exist_ok=True)
        path = root / "slot.sav"
        if content is not None:
            path.write_bytes(content)
        self.saves.add_path(game_id, SavePath(str(root), "directory", account))
        return path

    def test_dataset_rules_and_failed_or_not_modified_refresh(self):
        data = SaveManifest(self.data)
        first = data.install(SAMPLE, '"fixture"')
        self.assertEqual(first["appids"], 2)
        self.assertEqual(data.rules(500), data.rules(501))
        self.assertEqual(len(data.rules(500)[0]["paths"]), 8)
        self.assertEqual(data.rules(500)[0]["mixed"], ["<home>/screenshots"])
        self.assertTrue(data.rules(500)[0]["registry"])
        with self.assertRaises(ManagerError):
            data.install(b"!!python/object/apply:os.system [nothing]", '"bad"')
        self.assertEqual(SaveManifest(self.data).info(), first)
        client = SaveManifest(self.data)
        with patch.object(client.opener, "open", side_effect=HTTPError("https://test", 304, "not modified", {}, None)) as get:
            self.assertEqual(client.refresh(), first)
        request = get.call_args.args[0]
        self.assertEqual(dict((name.casefold(), value) for name, value in request.header_items())["if-none-match"],
                         '"fixture"')

    def test_untagged_recursive_scope_reopens_offline_and_captures_new_files(self):
        raw = b"""Fixture Adventure:
  steam: {id: 500}
  installDir: {FixtureID: {}}
  files:
    '<winDocuments>/Publisher/FixtureID/Progress/**/*.dk4': {when: [{os: windows, store: steam}]}
    '<winDocuments>/Publisher/FixtureID/Progress/settings.ini': {tags: [config]}
"""
        docs = self.temp / "Redirected Documents"
        root = docs / "Publisher/FixtureID/Progress"
        (root / "sub").mkdir(parents=True)
        (root / "fake.dk4").mkdir()
        for name in ("first.dk4", "sub/second.dk4", "settings.ini", "fake.dk4/private.txt"):
            (root / name).write_bytes(name.encode())
        game_id = self.game("Fixture Adventure", 500).game_id
        self.saves.set_root(str(self.temp / "backups"))
        self.saves.remember_probe(game_id, "prior untagged rule", "review")

        manifest = SaveManifest(self.data)
        metadata = {"version": sha256(raw).hexdigest(), "etag": '"old"', "updated": "original", "index_version": 2}
        with ZipFile(manifest.path, "w") as archive:
            archive.writestr("manifest.yaml", raw)
            archive.writestr("info.json", json.dumps(metadata))
            archive.writestr("index.json", '{"500":[]}')
        resolver = WindowsSavePaths(folders={"winDocuments": docs}, steam_roots=[])
        with patch.object(manifest, "refresh", side_effect=AssertionError("rebuild must be offline")):
            self.assertTrue(self.saves.needs_discovery(game_id))
            result = resolver.discover(500, manifest.rules(500))
        self.assertEqual(manifest.info(), {**metadata, "index_version": INDEX_VERSION, "appids": 1})
        with ZipFile(manifest.path) as archive:
            self.assertEqual(archive.read("manifest.yaml"), raw)
        self.assertEqual(discovery_state(result), "found", result)
        self.saves.apply_discovery(game_id, 500, result, result.paths)
        [scope] = self.saves.backup_paths(game_id)
        self.assertEqual((scope.path, scope.pattern, scope.source), (str(root), "**/*.dk4", UNTAGGED_FILE_SOURCE))
        first = Path(self.saves.backup(game_id, stopped))
        self.assertEqual({row["relative"] for row in validate_bundle(first)["files"]}, {"first.dk4", "sub/second.dk4"})
        history = sha256(first.read_bytes()).hexdigest()
        self.close_manager()
        self.open_manager()
        (root / "sub/new.dk4").write_bytes(b"new")
        self.assertTrue(self.saves.needs_discovery(game_id))
        with patch.object(SaveManifest, "rules", side_effect=AssertionError("offline backup uses saved scope")):
            second = Path(self.saves.backup(game_id, stopped))
        self.assertEqual({row["relative"] for row in validate_bundle(second)["files"]},
                         {"first.dk4", "sub/second.dk4", "sub/new.dk4"})
        self.assertEqual(sha256(first.read_bytes()).hexdigest(), history)
        with self.assertRaises(SaveConflict):
            self.saves.restore(game_id, self.saves.backups(game_id)[0]["id"], stopped)

    def test_untagged_shared_config_and_unbounded_scopes_are_not_probed(self):
        docs = self.temp / "Documents"
        root = docs / "FixtureID"
        root.mkdir(parents=True)
        (root / "slot.bin").write_bytes(b"slot")
        resolver = WindowsSavePaths(folders={"windocuments": docs}, steam_roots=[])
        entries = index_manifest(b"""Fixture Adventure:
  steam: {id: 500}
  installDir: {FixtureID: {}}
  files:
    '<winDocuments>/**/*.bin': {}
    '<winDocuments>/Publisher/Common/**/*.bin': {}
    '<winDocuments>/FixtureID': {}
    '<winDocuments>/FixtureID/**/*.*': {}
    '<winDocuments>/FixtureID/*.bin': {}
    '<winDocuments>/FixtureID/settings.bin': {tags: [config]}
    '<winDocuments>/FixtureID/unknown.bin': {tags: [future]}
    '<winDocuments>/FixtureID/linux.bin': {when: [{os: linux}]}
""")["500"]
        self.assertEqual(set(entries[0]["excluded"].values()), {"仅配置标签", "用途标签无法识别", "平台或商店不适用"})
        with patch("resourcemgr.save_paths.glob_existing", side_effect=AssertionError("unsafe scan")):
            result = resolver.discover(500, entries)
        self.assertEqual(discovery_state(result), "review", result)
        self.assertFalse(result.paths)
        self.assertTrue(any("纯配置规则重叠" in detail for detail in result.review))

    def test_legacy_untagged_rule_keeps_all_physical_locations(self):
        roaming = self.temp / "Roaming"
        steam = self.temp / "Steam"
        for account in (111, 222, 76561197960265839):
            folder = roaming / "FixtureID" / str(account)
            folder.mkdir(parents=True)
            (folder / "slot.bin").write_bytes(b"save")
        for account in (111, 222):
            (steam / "userdata" / str(account)).mkdir(parents=True)
        resolver = WindowsSavePaths(folders={"winappdata": roaming}, steam_roots=[steam])
        rules = [{"name": "Fixture Adventure", "paths": [], "registry": [],
                  "install_dirs": ["FixtureID"], "candidates": ["<winAppData>/FixtureID/<storeUserId>/*.bin"]}]
        discovery = resolver.discover(500, rules)
        self.assertEqual(len(discovery.paths), 3)
        self.assertEqual(discovery_state(discovery), "found")
        self.assertEqual({Path(item.path).name for item in discovery.paths}, {"111", "222", "76561197960265839"})

    def test_windows_known_paths_local_steam_libraries_and_accounts(self):
        data = SaveManifest(self.data)
        data.install(SAMPLE, "")
        steam = self.temp / "Steam"
        library = self.temp / "Games"
        (steam / "steamapps").mkdir(parents=True)
        games = library / "steamapps"
        installed = games / "common" / "Demo" / "Saves"
        installed.mkdir(parents=True)
        (games / "appmanifest_500.acf").write_text('"AppState" { "appid" "500" "installdir" "Demo" }')
        escaped = str(library).replace("\\", "\\\\")
        (steam / "steamapps" / "libraryfolders.vdf").write_text(
            f'"libraryfolders" {{ "0" {{ "path" "{escaped}" "apps" {{ "500" "1" }} }} }}')
        roaming = self.temp / "Real Roaming"
        folders = {"home": self.temp / "Profile", "windocuments": self.temp / "Redirected Documents",
                   "winappdata": roaming, "winsavedgames": self.temp / "Moved Saves",
                   "winlocallow": self.temp / "Low", "winprogramdata": self.temp / "System Data"}
        paths = [installed, folders["windocuments"] / "Demo/Slots/01",
                 folders["winsavedgames"] / "Demo", folders["winlocallow"] / "Demo",
                 folders["winprogramdata"] / "Demo"]
        for account in (111, 222):
            paths.append(steam / f"userdata/{account}/500/remote")
            paths.append(roaming / f"Demo/{76561197960265728 + account}")
        for path in paths:
            path.mkdir(parents=True, exist_ok=True)
            (path / "progress.dat").write_bytes(b"save")
        resolver = WindowsSavePaths(folders=folders, steam_roots=[steam])
        self.assertEqual(resolver.installed(500), [(library, installed.parent)])
        result = resolver.discover(500, data.rules(500))
        wildcard = folders["windocuments"] / "Demo/Slots"
        self.assertEqual({Path(item.path) for item in result.paths}, {paths[0], wildcard, *paths[2:]})
        self.assertEqual(next(item.pattern for item in result.paths if Path(item.path) == wildcard), "*")
        self.assertEqual({item.account for item in result.paths}, {"", "111", "222"})
        self.assertTrue(any("注册表" in note for note in result.notes))

    def test_contract_for_windows_variables_recursive_globs_and_safe_parent_reference(self):
        from resourcemgr.save_backup import source_files

        steam, library = self.temp / "Steam", self.temp / "Second Library"
        config = steam / "steamapps" / "libraryfolders.vdf"
        config.parent.mkdir(parents=True)
        config.write_text(f'"libraryfolders" {{ "1" {{ "path" "{library.as_posix()}" }} }}')
        base = library / "steamapps/common/Actual Install Dir"
        base.mkdir(parents=True)
        (base.parent.parent / "appmanifest_500.acf").write_text(
            '"AppState" { "appid" "500" "installdir" "Actual Install Dir" }'
        )
        folders = {key: self.temp / label for key, label in (
            ("home", "User Profile"), ("winAppData", "Redirected Roaming"),
            ("winLocalAppData", "Local"), ("winLocalAppDataLow", "Low"),
            ("winDocuments", "Redirected Docs"), ("winPublic", "Shared"),
            ("winProgramData", "System Data"), ("winDir", "Windows"),
        )}
        fixtures = {
            "<root>/separate/<game>/save.data": library / "separate/Actual Install Dir/save.data",
            "<base>/Saved/**/profile.json.gz.gcpf2": base / "Saved/Profiles/One/profile.json.gz.gcpf2",
            "<home>/Games/<osUserName>/data.bin": folders["home"] / "Games/FixtureUser/data.bin",
            "<home>/Documents/Fixture/data.bin": folders["winDocuments"] / "Fixture/data.bin",
            "<winAppData>/Fixture/data.bin": folders["winAppData"] / "Fixture/data.bin",
            "<winAppData>/Fixture/<storeUserId>/data.bin": folders["winAppData"] /
            "Fixture/76561197960265851/data.bin",
            "<winLocalAppData>/Fixture/data.bin": folders["winLocalAppData"] / "Fixture/data.bin",
            "<winLocalAppDataLow>/Fixture/data.bin": folders["winLocalAppDataLow"] / "Fixture/data.bin",
            "<winDocuments>/Fixture/Slots/data.bin": folders["winDocuments"] / "Fixture/Slots/data.bin",
            "<winPublic>/Fixture/data.bin": folders["winPublic"] / "Fixture/data.bin",
            "<winProgramData>/Fixture/inner/../data.bin": folders["winProgramData"] / "Fixture/data.bin",
            "<winDir>/Fixture/data.bin": folders["winDir"] / "Fixture/data.bin",
            "<root>/userdata/<storeUserId>/<storeGameId>/remote/progress": steam /
            "userdata/123/500/remote/progress",
        }
        for file in fixtures.values():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"fixture")
        resolver = WindowsSavePaths(folders=folders, steam_roots=[steam])
        with patch.dict("os.environ", {"USERNAME": "FixtureUser"}):
            for template, expected in fixtures.items():
                with self.subTest(template=template):
                    result = resolver.discover(500, [{"name": "Manifest name", "paths": [template], "registry": []}])
                    self.assertEqual(discovery_state(result), "found", result)
                    [scope] = result.paths
                    files = source_files(scope)
                    self.assertIn(expected.name if scope.kind == "file" else
                                  expected.relative_to(scope.path).as_posix(), files)
        (base.parent.parent / "appmanifest_500.acf").unlink()
        result = resolver.discover(500, [{"name": "Fixture", "paths": [
            "<root>/userdata/<storeUserId>/<storeGameId>/remote",
            "<winLocalAppDataLow>/Fixture",
        ], "registry": []}])
        self.assertFalse(resolver.installed(500))
        self.assertEqual(discovery_state(result), "found", result)
        self.assertEqual(len(result.paths), 2)
        for unsafe in ("<home>/../Fixture/data.bin", "<winDocuments>/**/*.sav",
                       "<root>/userdata/<storeUserId>/501/remote"):
            result = resolver.discover(500, [{"name": "Fixture", "paths": [unsafe], "registry": []}])
            self.assertEqual(discovery_state(result), "failed", result)

    def test_old_filtered_index_rebuilds_offline_from_exact_yaml(self):
        import json

        raw = b"""Cassette-shaped fixture:
  steam: {id: 500}
  files:
    <winAppData>/Game: {tags: [save, config]}
    <winAppData>/Other: {tags: [config]}
    <winAppData>/Unsorted: {}
    <home>/linux: {tags: [save], when: [{os: linux}]}
"""
        manifest = SaveManifest(self.data)
        info = {"version": sha256(raw).hexdigest(), "etag": '"old"', "updated": "original stamp", "appids": 1}
        with ZipFile(manifest.path, "w") as archive:
            archive.writestr("manifest.yaml", raw)
            archive.writestr("info.json", json.dumps(info))
            archive.writestr("index.json", '{"500":[{"paths":[]}]}')
        with patch.object(manifest, "refresh", side_effect=AssertionError("no network")):
            [rule] = manifest.rules(500)
        self.assertEqual(rule["mixed"], ["<winAppData>/Game"])
        self.assertEqual(rule["candidates"], ["<winAppData>/Unsorted"])
        self.assertEqual(set(rule["excluded"]), {"<winAppData>/Other", "<home>/linux"})
        self.assertEqual(SaveManifest(self.data).info(), {**info, "index_version": INDEX_VERSION})
        with ZipFile(manifest.path) as archive:
            self.assertEqual(archive.read("manifest.yaml"), raw)
        game = self.temp / "Roaming/Game"
        game.mkdir(parents=True)
        for suffix in ("gcpf", "gcpf1", "gcpf2"):
            (game / f"file1.json.gz.{suffix}").write_bytes(suffix.encode())
        resolver = WindowsSavePaths(folders={"winAppData": game.parent}, steam_roots=[])
        discovery = resolver.discover(500, [rule])
        self.assertEqual(discovery_state(discovery), "found")
        imported = self.game("Fixture", 500)
        self.saves.apply_discovery(imported.game_id, 500, discovery, discovery.paths)
        self.saves.set_root(str(self.temp / "backups"))
        path = Path(self.saves.backup(imported.game_id, stopped))
        self.assertEqual(len(validate_bundle(path)["files"]), 3)
        (game / "file2.json.gz.gcpf2").write_bytes(b"new")
        self.assertEqual(len(validate_bundle(Path(self.saves.backup(imported.game_id, stopped)))["files"]), 4)

    def test_probe_status_requires_completed_scan_and_stale_auto_path_can_be_replaced(self):
        game = self.game("Fixture", 500).game_id
        folder = self.temp / "Profile"
        root = folder / "Fixture"
        root.mkdir(parents=True)
        resolver = WindowsSavePaths(folders={"winDocuments": folder}, steam_roots=[])
        rules = [{"name": "Fixture", "paths": ["<winDocuments>/Fixture/*.bin"], "registry": []}]
        for result, label in (
            (resolver.discover(500, []), "路径未知"),
            (Discovery((), ("下载失败",), state="failed"), "识别失败"),
            (Discovery((), (), ("核对账号",)), "待确认"),
            (resolver.discover(500, rules), "未发现存档"),
        ):
            with self.subTest(label=label):
                self.saves.apply_discovery(game, 500, result)
                self.assertEqual(self.saves.presentation(game)[0], label)
        with self.manager.db:
            self.manager.db.execute("UPDATE save_probe SET note='legacy miss' WHERE game_id=?", (game,))
        self.assertEqual(self.saves.presentation(game)[0], "路径未知")
        stale = self.saves.add_path(game, SavePath(str(folder / "Old"/ "save.bin"), "file", source="automatic"))
        self.assertTrue(self.saves.needs_discovery(game))
        self.assertEqual(self.saves.presentation(game)[0], "路径失效")
        (root / "new.bin").write_bytes(b"new")
        result = resolver.discover(500, rules)
        self.saves.apply_discovery(game, 500, result, result.paths)
        self.assertEqual(self.saves.presentation(game)[0], "未备份")
        self.assertEqual(self.saves.paths(game)[0].key, stale.key)
        self.assertEqual(self.saves.paths(game)[0].source, "history")
        self.assertEqual(self.saves.backup_paths(game)[0].pattern, "*.bin")
        manual = self.saves.add_path(game, SavePath(str(self.temp / "Other" / "manual.bin"), "file"))
        self.assertFalse(self.saves.needs_discovery(game))
        self.saves.apply_discovery(game, 500, result, result.paths)
        self.assertIn(manual, self.saves.backup_paths(game))

    def test_backup_offline_restart_multiple_roots_and_versions(self):
        game = self.game("Game", 500)
        a = self.save(game.game_id, "one", b"one")
        b = self.save(game.game_id, "two", b"two")
        (b.parent / "unneeded.log").write_bytes(b"log data")
        self.saves.set_root(str(self.temp / "backups"))
        self.close_manager()
        self.open_manager()
        first = self.saves.backup(game.game_id, stopped)
        self.assertEqual(len(first.paths), 2)
        self.assertTrue(all(Path(path).parent.name == "500" for path in first.paths))
        self.assertEqual(self.saves.presentation(game.game_id)[0], "已备份")
        self.saves.set_root(str(self.temp / "other-backups"))
        second = self.saves.backup(game.game_id, stopped)
        self.assertNotEqual(first.id, second.id)
        self.assertTrue(all(Path(path).is_file() for path in first.paths))
        self.assertEqual({row["path"] for row in self.saves.backups(game.game_id)}, set(first.paths + second.paths))
        self.assertEqual((a.read_bytes(), b.read_bytes()), (b"one", b"two"))
        self.close_manager()
        volumes = [validate_bundle(Path(path)) for path in first.paths]
        self.assertEqual({(info["appid"], info["batch"], len(info["roots"])) for info in volumes}, {(500, first.id, 1)})
        self.assertEqual({info["roots"][0]["origin"] for info in volumes}, {str(a.parent), str(b.parent)})
        self.assertEqual({item["sha256"] for info in volumes for item in info["files"]},
                         {sha256(b"one").hexdigest(), sha256(b"two").hexdigest()})

    def test_empty_scope_and_batch_de_duplication(self):
        first = self.game("One", 500)
        empty = self.game("None", 501)
        mixed = self.game("Mixed", 502)
        self.save(first.game_id, "progress")
        self.save(empty.game_id, "empty", None)
        self.save(mixed.game_id, "m-one", account="111")
        self.save(mixed.game_id, "m-two", account="222")
        self.saves.set_root(str(self.temp / "backups"))
        cancel = Event()
        ids = [empty.game_id, first.game_id, first.game_id, mixed.game_id]
        seen = []
        result = backup_batch(self.saves, ids, stopped, cancel.is_set, lambda *progress: seen.append(progress))
        self.assertEqual([state for _, state, _ in result], ["failed", "done", "done"])
        self.assertEqual(len(seen), 3)
        self.assertFalse(self.saves.backups(empty.game_id))
        self.assertEqual(len(self.saves.backups(mixed.game_id)), 2)
        self.assertEqual(len(self.saves.backups(first.game_id)), 1)
        cancel.set()
        self.assertEqual([state for _, state, _ in backup_batch(
            self.saves, ids, stopped, cancel.is_set)], ["cancelled"] * 3)

    def test_partial_volume_success_and_overlap_deduplication(self):
        game = self.game("Progress", 500).game_id
        first = self.save(game, "one")
        branch = first.parent / "sub"
        branch.mkdir()
        (branch / "extra.sav").write_bytes(b"also save")
        self.saves.add_path(game, SavePath(str(branch), "directory"))
        second = self.save(game, "two")
        self.saves.set_root(str(self.temp / "backups"))
        from resourcemgr import save_backup
        original = save_backup.read_source

        def locked(path, info, output, cancel):
            if path == second:
                raise OSError("fixture access denied")
            return original(path, info, output, cancel)

        with patch.object(save_backup, "read_source", side_effect=locked):
            result = self.saves.backup(game, stopped)
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.paths), 1)
        self.assertIn("fixture access denied", result.failures[0])
        self.assertEqual(self.saves.presentation(game)[0], "部分备份成功")
        [row] = self.saves.backups(game)
        self.assertEqual((row["batch_status"], row["file_count"]), ("partial", 2))
        self.assertEqual({item["relative"] for item in validate_bundle(Path(result))["files"]},
                         {"slot.sav", "sub/extra.sav"})

    def restore_fixture(self):
        game = self.game("Recover", 500).game_id
        first = self.save(game, "one", b"historical-one")
        second = self.save(game, "two", b"historical-two")
        self.saves.set_root(str(self.temp / "backups"))
        batch = self.saves.backup(game, stopped)
        keys = tuple(item["id"] for item in self.saves.backups(game))
        first.unlink()
        second.unlink()
        return game, keys, first, second, Path(batch.paths[0])

    def test_restore_refuses_existing_save_and_preserves_its_bytes_size_sha256(self):
        game, key, first, second, archive = self.restore_fixture()
        second.write_bytes(b"my newer save must survive")
        before = (second.read_bytes(), second.stat().st_size, sha256(second.read_bytes()).hexdigest())
        with self.assertRaisesRegex(SaveConflict, "检测到现有存档"):
            self.saves.restore(game, key, stopped)
        self.assertFalse(first.exists())
        self.assertEqual(before, (second.read_bytes(), second.stat().st_size, sha256(second.read_bytes()).hexdigest()))
        self.assertEqual(self.saves.restore(game, key[0], stopped, export=self.temp / "manual-extract"), 1)
        self.assertTrue((self.temp / "manual-extract" / "backup-info.json").is_file())
        self.assertTrue(archive.is_file())
        second.unlink()
        second.parent.rmdir()
        self.assertEqual(self.saves.restore(game, key, stopped), 2)
        self.assertEqual((first.read_bytes(), second.read_bytes()), (b"historical-one", b"historical-two"))
        self.assertTrue(archive.is_file())

    def test_restore_rejects_corrupt_zip_and_running_game(self):
        game, key, first, second, archive = self.restore_fixture()
        with self.assertRaises(ManagerError):
            self.saves.restore(game, key, lambda _: RUNNING)
        for root in self.saves.paths(game):
            self.saves.remove_path(game, root.key)
        self.assertEqual(self.saves.restore(game, key, lambda _: UNKNOWN), 2)
        self.assertEqual(first.read_bytes(), b"historical-one")
        first.unlink()
        second.unlink()
        [choice] = [row["id"] for row in self.saves.backups(game) if row["origin"] == str(first.parent)]
        self.assertEqual(self.saves.restore(game, choice, lambda _: UNKNOWN, target=self.temp / "moved"), 1)
        self.assertEqual((self.temp / "moved/slot.sav").read_bytes(), b"historical-one")
        broken = self.temp / "broken.zip"
        with ZipFile(broken, "w") as zip_file:
            zip_file.writestr("../escape", "unsafe")
        with self.assertRaises(UnsafePath):
            validate_bundle(broken)
        archive.write_bytes(b"not a ZIP")
        with self.assertRaises(ManagerError):
            self.saves.restore(game, key, stopped)
        self.assertFalse(first.exists() or second.exists())

    def test_atomic_race_rollback_and_recovery_after_interruption(self):
        game, key, first, second, _ = self.restore_fixture()
        original = self.manager.transactions.publish_new
        count = 0
        collision = None

        def race(item, staged):
            nonlocal count, collision
            count += 1
            if count == 2:
                collision = target_path(item["root"], item["relative"])
                collision.write_bytes(b"external writer")
            return original(item, staged)

        with patch.object(self.manager.transactions, "publish_new", side_effect=race):
            with self.assertRaises(SaveConflict):
                self.saves.restore(game, key, stopped)
        self.assertEqual(collision.read_bytes(), b"external writer")
        self.assertEqual(sum(path.exists() for path in (first, second)), 1)
        collision.unlink()
        count = 0

        def interruption(item, staged):
            nonlocal count
            count += 1
            if count == 2:
                raise SystemExit(7)
            return original(item, staged)

        with patch.object(self.manager.transactions, "publish_new", side_effect=interruption):
            with self.assertRaises(SystemExit):
                self.saves.restore(game, key, stopped)
        self.assertEqual(sum(path.exists() for path in (first, second)), 1)
        self.close_manager()
        self.open_manager()
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(len(self.saves.backups(game)), 2)

    def test_directory_race_after_journal_creation_still_rolls_back(self):
        from resourcemgr.transactions import move_no_replace

        game, key, first, second, _ = self.restore_fixture()
        renamed = []

        def race(temp, destination):
            renamed.append(destination)
            if len(renamed) == 2:
                destination.mkdir()
            return move_no_replace(temp, destination)

        with patch("resourcemgr.transactions.move_no_replace", side_effect=race):
            with self.assertRaises(SaveConflict):
                self.saves.restore(game, key, stopped)
        self.assertFalse(renamed[0].exists())
        self.assertTrue(renamed[1].is_dir())
        self.assertFalse(self.manager.db.execute("SELECT 1 FROM operation").fetchone())

    def test_source_change_during_snapshot_and_store_scope(self):
        game = self.game("Working", 500).game_id
        source = self.save(game, "source", b"first snapshot")
        with self.assertRaisesRegex(ManagerError, "重叠"):
            self.saves.set_root(str(source.parent / "nested"))
        self.saves.set_root(str(self.temp / "backups"))
        from resourcemgr import save_backup
        actual = save_backup.read_source

        def modify(path, info, output, cancel):
            digest = actual(path, info, output, cancel)
            if output is not None:
                source.write_bytes(b"updated during backup")
            return digest

        with patch.object(save_backup, "read_source", side_effect=modify):
            with self.assertRaisesRegex(ManagerError, "变化"):
                self.saves.backup(game, stopped)
        self.assertEqual(self.saves.backups(game), [])
        self.assertFalse(list((self.temp / "backups").rglob("*.zip")))

    def test_resource_selection_rename_merge_and_delete_preserve_saves(self):
        existing = self.game("Existing", 500)
        spare = self.game("Spare", existing=existing.game_id)
        self.save(existing.game_id, "progress")
        self.saves.set_root(str(self.temp / "backups"))
        before = self.saves.paths(existing.game_id)
        self.manager.rename_game(existing.game_id, "Renamed")
        self.manager.select_source(existing.game_id, spare.package_id)
        self.assertEqual(self.saves.paths(existing.game_id), before)
        history = Path(self.saves.backup(existing.game_id, stopped))
        incoming = self.game("Container").game_id
        self.manager.merge_games((existing.game_id, incoming), incoming)
        self.assertEqual(self.saves.paths(incoming), before)
        self.assertEqual(len(self.saves.backups(incoming)), 1)
        self.manager.delete_resource(existing.package_id)
        self.manager.delete_resource(spare.package_id)
        other = self.manager.dashboard()["resources"][0]["id"]
        self.manager.delete_resource(other)
        self.manager.delete_game(incoming)
        self.assertTrue(history.is_file())
        self.assertIsNone(self.manager.db.execute("SELECT game_id FROM save_backup").fetchone()[0])

    def test_complete_migration_with_wal_and_no_silent_fallback(self):
        game = self.game("Migrate", 500)
        self.save(game.game_id, "progress")
        backup_dir = self.temp / "external-backups"
        deployed_dir = self.temp / "goes-outside-data"
        self.saves.set_root(str(backup_dir))
        self.manager.save_settings({"A": str(deployed_dir), "B": "", "C": ""})
        self.manager.install_resource(game.package_id)
        self.manager.save_theme("dark")
        SaveManifest(self.data).install(SAMPLE, '"old"')
        backup = Path(self.saves.backup(game.game_id, stopped))
        self.manager.db.execute("PRAGMA journal_mode=WAL")
        self.manager.websites.save("Fixture", "https://example.invalid", "")
        original = {name: self.manager.db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
                    for name in ("settings", "game", "game_steam", "package", "original_archive", "save_path",
                                 "save_backup", "installed_file", "resource_website")}
        before = {path.relative_to(self.data): sha256(path.read_bytes()).hexdigest()
                  for area in ("payloads", "archives") for path in (self.data / area).rglob("*") if path.is_file()}
        config = self.temp / "bootstrap" / "startup.json"
        target = self.temp / "relocated"
        self.assertEqual(relocate(self.manager, target, config), target)
        self.assertEqual(choose_location(config=config, environ={}).path, target)
        self.assertEqual(choose_location(self.temp / "isolated", config=config, environ={}).source, "command")
        with closing(sqlite3.connect(target / "manager.sqlite3")) as db:
            for table, records in original.items():
                self.assertEqual(db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall(),
                                 [tuple(row) for row in records])
        for local, expected in before.items():
            self.assertEqual(sha256((target / local).read_bytes()).hexdigest(), expected)
        self.assertTrue((deployed_dir / "script.lua").is_file())
        self.assertTrue(backup.is_file())
        self.assertTrue((self.data / "manager.sqlite3").is_file())
        probe = Manager(target)
        self.assertEqual(probe.dashboard()["theme"], "dark")
        probe.close()
        offline = self.temp / "unavailable"
        target.rename(offline)
        with self.assertRaises(ManagerError):
            choose_location(config=config, environ={})
        self.assertFalse(target.exists())

    def test_failed_move_preserves_current_database_and_startup_route(self):
        self.game("Existing", 500)
        config = self.temp / "bootstrap" / "startup.json"
        record_location(config, self.data)
        occupied = self.temp / "other-library"
        occupied.mkdir()
        (occupied / "untouched.txt").write_bytes(b"external file")
        with self.assertRaisesRegex(ManagerError, "已有内容"):
            relocate(self.manager, occupied, config)
        with patch("resourcemgr.data_location.verify_assets", side_effect=ManagerError("injected failure")):
            with self.assertRaisesRegex(ManagerError, "injected"):
                relocate(self.manager, self.temp / "new", config)
        self.assertEqual(choose_location(config=config, environ={}).path, self.data)
        self.assertTrue(open_library(self.data) is None)
        self.assertEqual((occupied / "untouched.txt").read_bytes(), b"external file")

    def test_schema_7_upgrade_keeps_resource_assets(self):
        game = self.game("Before upgrade", 500)
        with self.manager.db:
            self.manager.db.execute("INSERT INTO appearance VALUES (1, ?)", ("dark",))
        before = self.manager.dashboard()
        archived = next((self.data / "archives").rglob("*.zip"))
        expected = sha256(archived.read_bytes()).hexdigest()
        self.close_manager()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            db.executescript("""DROP TABLE save_path; DROP TABLE save_backup; DROP TABLE save_probe;
                DROP TABLE save_settings; PRAGMA user_version=7;""")
        self.open_manager()
        self.assertEqual(self.manager.dashboard(), before)
        self.assertEqual(self.saves.paths(game.game_id), [])
        self.assertEqual(sha256(archived.read_bytes()).hexdigest(), expected)
        backup, = self.data.glob("manager.pre-v8-*.sqlite3")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)

    def test_schema_8_keep_legacy_backup_and_enable_rediscovered_pattern(self):
        game = self.game("Old save selection", 500).game_id
        folder = self.temp / "legacy-saves"
        folder.mkdir()
        original = folder / "slot1.sav"
        original.write_bytes(b"old progress")
        template = "<winDocuments>/Game/*.sav"
        old = self.saves.add_path(game, SavePath(str(original), "file", template=template, source="automatic"))
        self.saves.set_root(str(self.temp / "backups"))
        archive = Path(self.saves.backup(game, stopped))
        # Remove the optional field to match the ZIP manifest written by v0.5.0.
        import json
        with ZipFile(archive) as bundle:
            entries = {name: bundle.read(name) for name in bundle.namelist()}
        receipt = json.loads(entries["backup-info.json"])
        receipt["format"] = 1
        receipt.pop("batch", None)
        for root in receipt["roots"]:
            root.pop("pattern", None)
            root.pop("origin", None)
        entries["backup-info.json"] = json.dumps(receipt).encode()
        with ZipFile(archive, "w") as bundle:
            for name, data in entries.items():
                bundle.writestr(name, data)
        old_digest = sha256(archive.read_bytes()).hexdigest()
        with self.manager.db:
            self.manager.db.execute("UPDATE save_backup SET size=?, digest=?, mtime=?", (
                archive.stat().st_size, old_digest, archive.stat().st_mtime_ns,
            ))
        [history] = self.saves.backups(game)
        self.close_manager()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            db.executescript("ALTER TABLE save_path DROP COLUMN pattern; PRAGMA user_version=8;")
        self.open_manager()
        self.assertEqual(self.saves.paths(game), [old])
        self.assertEqual(self.saves.backups(game), [history])
        another = folder / "slot2.sav"
        another.write_bytes(b"outside old scope")
        self.assertEqual([file["relative"] for file in
                          validate_bundle(Path(self.saves.backup(game, stopped)))["files"]], ["slot1.sav"])
        new = self.saves.add_path(game, SavePath(str(folder), "directory", template=template,
                                               source="automatic", pattern="*.sav"))
        self.assertEqual(self.saves.backup_paths(game), [new])
        self.assertEqual(self.saves.paths(game), [old, new])
        self.assertEqual({file["relative"] for file in
                          validate_bundle(Path(self.saves.backup(game, stopped)))["files"]}, {"slot1.sav", "slot2.sav"})
        original.unlink()
        self.assertEqual(self.saves.restore(game, history["id"], stopped), 1)
        self.assertEqual(original.read_bytes(), b"old progress")
        self.assertEqual(another.read_bytes(), b"outside old scope")
        self.assertEqual(sha256(archive.read_bytes()).hexdigest(), old_digest)
        [backup] = self.data.glob("manager.pre-v9-*.sqlite3")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 8)

    def test_shared_folder_wildcard_requires_manual_configuration(self):
        root = self.temp / "Documents"
        root.mkdir()
        (root / "personal.sav").write_bytes(b"outside any game folder")
        resolver = WindowsSavePaths(folders={"windocuments": root}, steam_roots=[])
        found = resolver.discover(500, [{"name": "Bad root", "paths": ["<winDocuments>/*.sav"],
                                        "registry": False, "launch": []}])
        self.assertEqual(found.paths, ())
        self.assertTrue(review_discovery(found))
