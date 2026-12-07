import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from resourcemgr.filesystem import ManagerError
from resourcemgr.save_acceptance import verify_restore_fixture
from resourcemgr.save_engine import LudusaviProvider, Rule, classify_rule, parse_preview, unique_fields
from resourcemgr.save_manifest import SaveManifest
from resourcemgr.save_paths import STEAM_ID_OFFSET, WindowsSavePaths, discovery_state


@unittest.skipUnless(__import__("os").name == "nt", "Windows CLI distribution")
class EngineTest(unittest.TestCase):
    def setUp(self):
        build = Path.cwd() / "build"
        build.mkdir(exist_ok=True)
        area = TemporaryDirectory(prefix="save-engine-", dir=build)
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()
        self.profile = self.root / "profile"
        self.saved = self.profile / "Redirected Saves"
        self.steam = self.root / "Steam"
        self.steam.mkdir()
        self.manifest = SaveManifest(self.root)
        self.system = WindowsSavePaths(
            folders={"home": self.profile, "winsavedgames": self.saved}, steam_roots=[self.steam])
        self.engine = LudusaviProvider(self.manifest, system=self.system)

    def write(self, path, data=b"save"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def entries(self, rules):
        self.appid = 1234567
        self.engine.manifest = type("ManifestFixture", (), {
            "path": self.root / "unused.zip",
            "engine_entries": lambda _, appid: (("Fixture", {"files": rules}),) if appid == self.appid else (),
            "engine_raw": lambda _: json.dumps({"Fixture": {"steam": {"id": self.appid},
                                                           "files": rules}}).encode(),
        })()

    def scan(self):
        return self.engine.discover_many([self.appid])[self.appid]

    def test_cli_saved_games_primary_and_mirror_ignore_marker_and_config(self):
        self.entries({"<home>/Saved Games/Fixture/Saves": {"tags": ["save"]},
                      "<home>/Saved Games/Fixture/Saves/type.xml": {"tags": ["config"]}})
        marker = self.write(self.saved / "Fixture/Saves/steam_autocloud.vdf")
        self.assertEqual(discovery_state(self.scan()), "empty")
        mirror = self.steam / f"userdata/111/{self.appid}/ac/WinSavedGames/Fixture/Saves"
        expected = self.write(mirror / "slot.xyz")
        self.assertEqual([x.path for x in self.scan().files], [str(expected)])
        self.assertEqual(self.scan().paths[0].account, "111")
        primary = self.write(marker.parent / "profile.xyz")
        self.write(marker.parent / "type.xml")
        self.assertEqual({x.path for x in self.scan().files}, {str(primary), str(expected)})
        second = self.write(marker.parent / "new.xyz")
        self.assertEqual({x.path for x in self.scan().files}, {str(primary), str(second), str(expected)})
        self.assertEqual({x.path for x in self.scan().paths}, {str(primary.parent), str(expected.parent)})

    def test_multiple_steamid64_accounts_in_user_profile(self):
        self.entries({"<home>/Saved Games/Fixture/<storeUserId>": {"tags": ["save"]}})
        for short in (111, 222):
            (self.steam / "userdata" / str(short)).mkdir(parents=True, exist_ok=True)
            self.write(self.saved / "Fixture" / str(STEAM_ID_OFFSET + short) / "slot.sav")
        result = self.scan()
        self.assertEqual(discovery_state(result), "found")
        self.assertEqual({x.account for x in result.files}, {"111", "222"})

    def test_implicit_same_app_userdata_is_kept_from_the_native_scan(self):
        self.entries({"<home>/Saved Games/Fixture/SaveData": {"tags": ["save"]}})
        source = self.write(self.steam / f"userdata/111/{self.appid}/remote/progress.sav")
        rule = Rule(self.appid, "<root>/userdata/<storeUserId>/<storeGameId>/ac/WinSavedGames/Fixture/SaveData",
                    "save", "Fixture", ())
        self.assertFalse(self.engine._within_rule(source, rule, "111"))
        self.assertEqual([item.path for item in self.scan().files], [str(source)])

    def test_history_without_userdata_keeps_both_directories(self):
        self.entries({"<home>/Saved Games/Fixture/<storeUserId>": {"tags": ["save"]}})
        present = self.write(self.saved / "Fixture" / "111" / "slot.sav")
        migrated = self.write(self.saved / "Fixture" / "222" / "slot.sav")
        (self.steam / "userdata/111").mkdir(parents=True)
        raw = self.scan()
        self.assertEqual(discovery_state(raw), "found")
        self.assertEqual({item.path for item in raw.files}, {str(present), str(migrated)})
        self.assertEqual({scope.path for scope in raw.paths}, {str(present.parent), str(migrated.parent)})

    def test_native_input_is_exact_and_config_size_race_does_not_poison_progress(self):
        rules = {"<home>/Saved Games/Fixture/Saves": {"tags": ["save"]},
                 "<home>/Saved Games/Fixture/Saves/controls.xml": {"tags": ["config"]}}
        self.entries(rules)
        save = self.write(self.saved / "Fixture/Saves/progress.sav")
        config = self.write(save.with_name("controls.xml"), b"changed config")
        native = {"decision": "Processed", "files": {
            str(save): {"bytes": 4, "change": "New"}, str(config): {"bytes": 1, "change": "New"}}}
        expected = self.engine.manifest.engine_raw()

        def preview(payload, cancel, titles):
            if isinstance(payload, bytes):
                self.assertEqual(payload, expected)
                self.assertEqual(titles, ("Fixture",))
                return {"Fixture": native}
            return {key: {"decision": "Processed", "files": {
                str(config): {"bytes": 1, "change": "New"}}}
                    for key, item in payload.items()
                    if next(iter(item["files"])).endswith("controls.xml")}
        with patch.object(self.engine, "_preview", side_effect=preview):
            result = self.scan()
        self.assertEqual(discovery_state(result), "found")
        self.assertEqual([item.path for item in result.files], [str(save)])
        self.assertTrue(any("纯配置" in item and "controls.xml" in item for item in result.notes))

    def test_partial_json_and_batch_failure_stay_scoped(self):
        from time import monotonic
        valid = {"decision": "Processed", "files": {}}
        partial = {"decision": "Processed", "files": {"broken": {"failed": True}}}
        data = {"overall": {"totalGames": 2, "processedGames": 2}, "games": {"OK": valid, "Bad": partial},
                "errors": {"someGamesFailed": True}}
        self.assertEqual(set(parse_preview(json.dumps(data), ("OK", "Bad"), 1, "warning")), {"OK", "Bad"})
        del data["errors"]
        self.assertEqual(set(parse_preview(json.dumps(data), ("OK", "Bad"), 0, "warning")), {"OK", "Bad"})
        with self.assertRaises(ValueError):
            parse_preview(json.dumps(data), ("OK", "Bad"), 1, "failed")

        def preview(payload, cancel, titles):
            if "Broken" in titles:
                raise ManagerError("unreadable stdout")
            return {"Good": valid}
        with patch.object(self.engine, "_preview", side_effect=preview):
            found, errors, _ = self.engine._scan_group(b"fixture", ("Good", "Broken"), lambda: False, monotonic() + 5)
        self.assertEqual(found, {"Good": valid})
        self.assertEqual(errors, {"Broken": "unreadable stdout"})

    def test_native_multilibrary_install_rule(self):
        self.entries({"<base>/Saves/**/*.xyz": {"tags": ["save"]}})
        external = self.root / "SteamLibrary"
        self.write(self.steam / "steamapps/libraryfolders.vdf", (
            '"libraryfolders" { "0" { "path" "'+self.steam.as_posix()+'" } '
            '"1" { "path" "'+external.as_posix()+'" "apps" { "'+str(self.appid)+'" "12" } } }').encode())
        self.write(external / f"steamapps/appmanifest_{self.appid}.acf",
                   ('"AppState" { "appid" "'+str(self.appid)+'" "installdir" "Fixture" }').encode())
        save = self.write(external / "steamapps/common/Fixture/Saves/slot.xyz")
        self.engine = LudusaviProvider(self.engine.manifest, system=self.system)
        self.assertEqual([item.path for item in self.scan().files], [str(save)])

    def test_incomplete_output_is_not_a_backup_candidate(self):
        self.entries({"<home>/Fixture/*": {"tags": ["save"]}})
        for reply in ({"decision": "Ignored", "files": {}},
                      {"decision": "Processed", "files": {"somewhere": {"failed": True}}}):
            with patch.object(self.engine, "_preview", return_value={"Fixture": reply}):
                self.assertEqual(self.scan().state, "failed")
        with patch.object(self.engine, "_preview", side_effect=ManagerError("cancelled")):
            self.assertEqual(self.scan().state, "failed")
        with self.assertRaises(ValueError):
            json.loads('{"decision":"Processed","decision":"Ignored"}', object_pairs_hook=unique_fields)

    def test_policy_keeps_unknown_tags_out_and_filters_non_save_workspace(self):
        self.assertEqual(classify_rule("<home>/Fixture/**/*.xyz", {}, ("Fixture",), "Fixture")[0], "untagged")
        self.assertEqual(classify_rule("<winDocuments>/**/*.*", {}, ("Fixture",), "Fixture")[0], "review")
        self.assertEqual(classify_rule("<home>/Fixture/file.xyz", {"tags": ["unknown"]}, (), "Fixture")[0],
                         "unsupported")
        self.assertEqual(classify_rule("<home>/Fixture/file.xyz", {"tags": ["config"]}, (), "Fixture")[0],
                         "config")
        source = self.profile / "Fixture"
        entries = [(source / filename, "", 1) for filename in ("slot.es3", "GameLog_2026.txt",
                   "AccountSettings_LOCAL.dat", "mod/huge.zip", "moddata/ignored.json", "settings.cfg")]
        selected, omitted = self.engine._consume_rule(entries, Rule(1, "<home>/Fixture", "mixed", "Fixture", ()))
        self.assertEqual(selected, entries[:1])
        self.assertEqual(omitted, 5)

    def test_restore_fixture_rejects_overwrite_then_restores_both_files(self):
        self.assertEqual(verify_restore_fixture(self.root / "verification"), 0)

