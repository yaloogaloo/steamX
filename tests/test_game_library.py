from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from resourcemgr import migration
from resourcemgr.filesystem import ManagerError
from resourcemgr.service import Manager, matching_games


class GameLibraryTest(unittest.TestCase):
    def setUp(self):
        build = Path("build").resolve()
        build.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="stage004-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.open_manager()
        self.lua = self.root / "lua"
        self.manifest = self.root / "manifest"
        self.manager.save_settings({"A": str(self.lua), "B": str(self.manifest), "C": str(self.root / "core")})

    def open_manager(self):
        self.manager = Manager(self.data)
        self.addCleanup(self.manager.close)

    def archive(self, name, **files):
        path = self.root / f"{name}.zip"
        with ZipFile(path, "w") as archive:
            for relative, content in files.items():
                archive.writestr(relative, content)
        return path

    def game(self, game_id):
        return next(game for game in self.manager.dashboard()["games"] if game["id"] == game_id)

    def db_rows(self, *tables):
        return {table: self.manager.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in tables}

    def test_v3_migration_is_atomic_lossless_and_idempotent(self):
        first = self.archive("first", **{"first.lua": b"lua", "first.manifest": b"manifest"})
        second = self.archive("second", **{"second.lua": b"lua"})
        self.manager.import_resource(first)
        self.manager.import_resource(second)
        self.manager.import_core(self.archive("runtime", **{"core.bin": b"core"}))
        for entry in self.manager.dashboard()["resources"]:
            self.manager.edit(entry["id"], "Same name", "https://example.invalid", "Description")
            self.manager.install_resource(entry["id"])
        self.manager.save_theme("dark")
        tables = ("package", "original_archive", "payload_file", "installed_file", "settings",
                  "deployment", "appearance")
        previous = self.db_rows(*tables)
        files = {path.relative_to(self.data): path.read_bytes() for area in ("archives", "payloads")
                 for path in (self.data / area).rglob("*") if path.is_file()}
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as old:
            old.executescript("""DROP TABLE resource_website; DROP VIEW game_deployer; DROP TABLE game_source;
                DROP TABLE package_game; DROP TABLE game; PRAGMA user_version = 3;""")
        with patch.object(migration, "GAMES", migration.GAMES + ("INVALID SQL",)):
            with self.assertRaises(ManagerError):
                Manager(self.data)
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(old.execute("SELECT name FROM sqlite_master WHERE name = 'game'").fetchone())
        self.open_manager()
        self.assertEqual(self.db_rows(*tables), previous)
        snapshot = self.manager.dashboard()
        self.assertEqual([game["name"] for game in snapshot["games"]], ["Same name", "Same name"])
        self.assertIsNone(snapshot["core"]["game_id"])
        self.assertEqual(len({game["id"] for game in snapshot["games"]}), 2)
        self.assertEqual(len(list(self.data.glob("manager.pre-v4-*.sqlite3"))), 2)
        for path, content in files.items():
            self.assertEqual((self.data / path).read_bytes(), content)
        mappings = self.db_rows("game", "package_game")
        self.manager.close()
        self.open_manager()
        self.assertEqual(self.db_rows("game", "package_game"), mappings)

    def test_assign_rename_and_move_preserve_assets_and_deployment(self):
        result = self.manager.import_resource(self.archive("first", **{"first.lua": b"one"}), game_name="Original")
        game_id = result.game_id
        first, = self.game(game_id)["packages"]
        self.manager.install_resource(first["id"])
        result = self.manager.import_resource(self.archive("second", **{"second.manifest": b"two"}), game_id=game_id)
        self.assertEqual(result.game_id, game_id)
        previous = self.db_rows("package", "original_archive", "payload_file", "deployment", "installed_file")
        files = {path: path.read_bytes() for area in ("archives", "payloads")
                 for path in (self.data / area).rglob("*") if path.is_file()}
        self.manager.rename_game(game_id, "New title")
        second = next(package for package in self.game(game_id)["packages"] if package["id"] != first["id"])
        with self.assertRaises(ManagerError):
            self.manager.move_resource(first["id"], game_name="Blocked container")
        target = self.manager.move_resource(second["id"], game_name="New container")
        self.assertEqual(self.game(game_id)["name"], "New title")
        self.assertEqual(len(self.game(game_id)["packages"]), 1)
        self.assertEqual(self.game(target)["packages"][0]["id"], second["id"])
        self.assertEqual(self.game(game_id)["groups"]["A"]["state"], "installed")
        self.assertEqual((self.lua / "first.lua").read_bytes(), b"one")
        self.assertEqual(self.db_rows(*previous), previous)
        for path, content in files.items():
            self.assertEqual(path.read_bytes(), content)
        with self.assertRaises(ManagerError):
            self.manager.delete_game(target)
        self.manager.move_resource(second["id"], game_id=game_id)
        self.manager.delete_game(target)
        self.assertEqual(len(self.game(game_id)["packages"]), 2)

    def test_failed_assignment_leaves_no_game_or_assets(self):
        archive = self.archive("valid", **{"a.lua": b"a"})
        with self.assertRaises(ManagerError):
            self.manager.import_resource(archive, game_id="missing")
        with self.assertRaises(ManagerError):
            self.manager.import_resource(archive, game_name=" ")
        self.assertFalse(self.manager.games())
        self.assertFalse(self.manager.dashboard()["resources"])
        self.assertFalse(list((self.data / "archives").glob("*/*/*")))
        self.assertFalse(list((self.data / "payloads").iterdir()))

    def test_game_status_uses_only_the_active_source(self):
        result = self.manager.import_resource(
            self.archive("first", **{"first.lua": b"lua", "first.manifest": b"a"})
        )
        game_id = result.game_id
        first, = self.game(game_id)["packages"]
        self.manager.import_resource(
            self.archive("second", **{"second.lua": b"second", "second.manifest": b"b"}), game_id=game_id
        )
        self.manager.install_resource(first["id"])
        game = self.game(game_id)
        for slot in ("A", "B"):
            self.assertEqual(game["groups"][slot]["state"], "installed")
            self.assertFalse(game["groups"][slot]["abnormal"])
        self.manager.remove_resource(first["id"], ("A",))
        self.assertEqual(self.game(game_id)["groups"]["A"]["state"], "inactive")
        (self.manifest / "first.manifest").unlink()
        self.assertEqual(self.game(game_id)["groups"]["B"]["state"], "missing")
        self.assertTrue(self.game(game_id)["groups"]["B"]["abnormal"])
        self.manager.recover_manifests(first["id"])
        self.assertTrue((self.manifest / "first.manifest").is_file())
        self.assertFalse((self.manifest / "second.manifest").exists())
        self.assertFalse((self.lua / "first.lua").exists())
        self.assertFalse(self.game(game_id)["groups"]["B"]["abnormal"])

    def create_game_package(self, name):
        archive = self.archive(name, **{f"{name}.lua": name.encode()})
        game_id = self.manager.import_resource(archive).game_id
        return game_id, self.game(game_id)["packages"][0]["id"]

    def test_duplicate_name_requires_deliberate_target_and_preserves_legacy_games(self):
        source, _ = self.create_game_package("Source")
        first, _ = self.create_game_package("Name")
        second, _ = self.create_game_package("Old")
        with self.manager.db:
            self.manager.db.execute("UPDATE game SET name = 'nAME' WHERE id = ?", (second,))
        all_before = self.db_rows("game", "package_game", "package", "original_archive", "asset_cleanup")
        self.assertEqual({g["id"] for g in matching_games(self.manager.games(), "  NAME  ")}, {first, second})
        self.assertFalse(matching_games([{"id": "exact", "name": "Straße"}], "STRASSE"))
        with self.assertRaises(ManagerError):
            self.manager.rename_game(source, "  name  ")
        extra = self.archive("extra", **{"extra.lua": b"additional"})
        with self.assertRaises(ManagerError):
            self.manager.import_resource(extra, game_name="nAmE")
        self.assertEqual(self.db_rows(*all_before), all_before)
        self.manager.import_resource(extra, game_id=second)
        self.assertEqual(len(self.game(second)["packages"]), 2)
        self.assertEqual(len(self.game(first)["packages"]), 1)

    def test_batch_move_and_merge_preserve_archives_and_installed_ownership(self):
        source, a = self.create_game_package("Alpha")
        other, b = self.create_game_package("Bravo")
        destination, c = self.create_game_package("Charlie")
        self.manager.install_resource(c)
        tables = ("package", "original_archive", "payload_file", "deployment", "installed_file")
        before = self.db_rows(*tables)
        files = {path: path.read_bytes() for area in (self.data / "archives", self.data / "payloads", self.lua)
                 for path in area.rglob("*") if path.is_file()}
        target, empty = self.manager.move_resources(
            (a, b, a), game_id=destination, expected_origins={a: source, b: other}
        )
        self.assertEqual(target, destination)
        self.assertEqual({game["id"] for game in empty}, {source, other})
        self.assertEqual(self.game(target)["groups"]["A"]["state"], "installed")
        self.manager.move_resource(b, game_id=source)
        count = self.manager.merge_games(
            (source, target, other), target, name="Combined",
            expected_packages={source: {b}, target: {a, c}, other: set()}
        )
        self.assertEqual(count, 3)
        self.assertEqual([(g["id"], g["name"]) for g in self.manager.games()], [(target, "Combined")])
        self.assertEqual({entry["id"] for entry in self.game(target)["packages"]}, {a, b, c})
        self.assertEqual(self.db_rows(*tables), before)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_association_transactions_reject_stale_preview_and_rollback(self):
        source, a = self.create_game_package("Alpha")
        other, b = self.create_game_package("Bravo")
        target, c = self.create_game_package("Charlie")
        before = self.db_rows("game", "package_game", "package", "original_archive")
        with self.assertRaises(ManagerError):
            self.manager.move_resources((a,), game_id=target, expected_origins={a: other})
        with self.assertRaises(ManagerError):
            self.manager.merge_games((source, target), target, expected_packages={source: set(), target: {c}})
        self.manager.db.executescript(f"""CREATE TEMP TRIGGER fail_second
            BEFORE UPDATE OF game_id ON package_game WHEN OLD.package_id = '{b}'
            BEGIN SELECT RAISE(ABORT, 'test batch interruption'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.manager.move_resources((a, b), game_name="Rolled back game")
        with self.assertRaises(sqlite3.IntegrityError):
            self.manager.merge_games((source, other, target), target, name="Rolled back rename")
        self.assertEqual(self.db_rows(*before), before)
        self.assertEqual(self.manager.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def alternatives(self):
        archive_a = self.archive("first", **{"shared.lua": b"AAAA", "a.manifest": b"manifest A"})
        archive_b = self.archive("second", **{"shared.lua": b"BBBB", "b.manifest": b"manifest B"})
        game = self.manager.import_resource(archive_a).game_id
        a = self.game(game)["selected_package_id"]
        self.manager.import_resource(archive_b, game_id=game)
        b = next(package["id"] for package in self.game(game)["packages"] if package["id"] != a)
        self.assertEqual(self.game(game)["selected_package_id"], a)
        return game, a, b

    def test_consume_only_selected_alternative_and_replace_without_losing_assets(self):
        game, a, b = self.alternatives()
        files = {path: path.read_bytes() for name in ("archives", "payloads")
                 for path in (self.data / name).rglob("*") if path.is_file()}
        self.manager.select_source(game, b)
        self.assertFalse(self.lua.exists())
        self.manager.close()
        self.open_manager()
        self.assertEqual(self.game(game)["selected_package_id"], b)
        with self.assertRaises(ManagerError):
            self.manager.install_resource(a)
        self.manager.install_game(game)
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"BBBB")
        self.assertFalse((self.manifest / "a.manifest").exists())
        self.assertTrue((self.manifest / "b.manifest").is_file())
        self.assertEqual(self.manager.manifest_deployments(), [b])
        self.assertFalse(self.game(game)["groups"]["A"]["abnormal"])
        self.manager.select_source(game, a)
        self.assertEqual(self.game(game)["active_package_id"], b)
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"BBBB")
        (self.manifest / "b.manifest").unlink()
        self.assertEqual(self.manager.recover_manifests(a).count, 0)
        self.manager.recover_game_manifest(game)
        self.assertTrue((self.manifest / "b.manifest").is_file())
        self.manager.install_game(game)
        self.assertEqual(self.game(game)["active_package_id"], a)
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"AAAA")
        self.assertTrue((self.manifest / "a.manifest").is_file())
        self.assertFalse((self.manifest / "b.manifest").exists())
        self.manager.uninstall_game(game)
        self.assertIsNone(self.game(game)["active_package_id"])
        self.assertEqual(self.game(game)["selected_package_id"], a)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_partial_switch_to_manifest_only_and_asset_integrity(self):
        game, a, b = self.alternatives()
        self.manager.install_game(game)
        self.manager.remove_resource(a, ("A",))
        self.manager.select_source(game, b)
        self.manager.install_game(game, ("B",))
        self.assertFalse((self.lua / "shared.lua").exists())
        self.assertFalse((self.manifest / "a.manifest").exists())
        self.assertTrue((self.manifest / "b.manifest").is_file())
        self.manager.import_resource(self.archive("manifest-only", **{"only.manifest": b"only"}), game_id=game)
        chosen = next(package["id"] for package in self.game(game)["packages"] if package["name"] == "manifest-only")
        self.manager.select_source(game, chosen)
        with self.assertRaises(ManagerError):
            self.manager.install_game(game, ("A",))
        self.assertEqual(self.game(game)["active_package_id"], b)
        self.manager.install_game(game, ("B",))
        self.assertFalse((self.lua / "shared.lua").exists())
        self.assertFalse((self.manifest / "a.manifest").exists())
        self.assertEqual(self.game(game)["groups"]["A"]["state"], "absent")
        self.assertEqual(self.game(game)["groups"]["B"]["state"], "installed")
        item = self.manager._payloads(a)[0]
        (self.data / "payloads" / a / item["cache_name"]).write_bytes(b"corrupt")
        self.assertIn("缓存缺失或内容损坏", self.manager.asset_health(a))
        self.assertFalse(self.game(game)["groups"]["B"]["abnormal"])

    def test_switch_rollback_and_process_recovery(self):
        game, a, b = self.alternatives()
        self.manager.install_game(game)
        self.manager.select_source(game, b)
        before = self.db_rows("deployment", "installed_file", "game_source")
        payload = self.manager._payloads(b)[0]
        cache_file = self.data / "payloads" / b / payload["cache_name"]
        original = cache_file.read_bytes()
        receipt = self.manager.archives.receipt(b)
        archive = self.manager.archives.path(receipt["path"])
        held = self.root / "stored-zip"
        archive.rename(held)
        cache_file.write_bytes(b"XXXX")
        with self.assertRaises(ManagerError):
            self.manager.install_game(game)
        self.assertEqual(self.db_rows(*before), before)
        self.assertTrue((self.manifest / "a.manifest").is_file())
        held.rename(archive)
        cache_file.write_bytes(original)
        publish = self.manager.transactions.publish

        def fail(item, source):
            publish(item, source)
            raise PermissionError("simulated locked target")

        with patch.object(self.manager.transactions, "publish", side_effect=fail):
            with self.assertRaises(PermissionError):
                self.manager.install_game(game)
        self.assertEqual(self.db_rows(*before), before)
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"AAAA")
        self.assertTrue((self.manifest / "a.manifest").is_file())
        self.manager.close()
        child = """
import os, sys
from pathlib import Path
from resourcemgr.service import Manager
manager = Manager(Path(sys.argv[1]))
publish = manager.transactions.publish
def crash(item, source):
    publish(item, source)
    os._exit(86)
manager.transactions.publish = crash
manager.install_game(sys.argv[2])
"""
        result = subprocess.run([sys.executable, "-c", child, str(self.data), game], timeout=15)
        self.assertEqual(result.returncode, 86)
        self.open_manager()
        self.assertEqual(self.db_rows(*before), before)
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"AAAA")
        self.assertTrue((self.manifest / "a.manifest").is_file())
        self.assertFalse((self.manifest / "b.manifest").exists())
        self.assertEqual(self.db_rows("operation", "action"), {"operation": [], "action": []})

    def test_v4_mix_migrates_without_physical_changes_and_explicitly_organizes(self):
        game, a, b = self.alternatives()
        self.manager.install_game(game)
        self.manager._deploy(b, ("A", "B"))  # Reproduce the v0.3.1 contract only inside this fixture.
        no_source, _, _ = self.new_uninstalled_pair()
        before = self.db_rows("package", "game", "package_game", "deployment", "installed_file", "original_archive")
        deployed = {path: path.read_bytes() for root in (self.lua, self.manifest) for path in root.iterdir()}
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as old:
            old.executescript("""DROP TABLE resource_website; DROP VIEW game_deployer;
                DROP TABLE game_source; PRAGMA user_version = 4;""")
        self.open_manager()
        self.assertTrue(self.game(game)["mixed"])
        self.assertIsNone(self.game(game)["selected_package_id"])
        self.assertIsNone(self.game(no_source)["selected_package_id"])
        with self.assertRaises(ManagerError):
            self.manager.install_game(no_source)
        self.assertEqual(self.db_rows(*before), before)
        self.assertEqual({path: path.read_bytes() for path in deployed}, deployed)
        self.assertEqual(len(list(self.data.glob("manager.pre-v5-*.sqlite3"))), 1)
        self.assertEqual(self.manager.manifest_deployments(), [])
        with self.assertRaises(ManagerError):
            self.manager.uninstall_game(game)
        with self.assertRaises(ManagerError):
            self.manager.delete_resource(a)
        self.manager.select_source(game, a)
        self.manager.organize_game(game, a)
        self.assertEqual(self.game(game)["active_package_id"], a)
        self.assertFalse(self.game(game)["mixed"])
        self.assertEqual((self.lua / "shared.lua").read_bytes(), b"AAAA")
        self.assertFalse((self.manifest / "b.manifest").exists())
        self.assertEqual(self.db_rows("package", "original_archive"),
                         {table: before[table] for table in ("package", "original_archive")})

    def new_uninstalled_pair(self):
        game, a = self.create_game_package("Undeployed")
        self.manager.import_resource(self.archive("Extra", **{"extra.lua": b"extra"}), game_id=game)
        b = next(package["id"] for package in self.game(game)["packages"] if package["id"] != a)
        return game, a, b

    def test_merge_move_and_delete_enforce_source_references(self):
        game, a, b = self.alternatives()
        other, c = self.create_game_package("Other")
        self.manager.install_game(game)
        self.manager.install_game(other)
        with self.assertRaises(ManagerError):
            self.manager.merge_games((game, other), game)
        self.manager.select_source(game, b)
        self.manager.move_resource(b, game_id=other)
        self.assertEqual(self.game(game)["selected_package_id"], a)
        self.assertEqual(self.game(other)["active_package_id"], c)
        self.manager.uninstall_game(other)
        self.manager.merge_games((game, other), other)
        self.assertEqual(self.game(other)["active_package_id"], a)
        self.assertEqual(self.game(other)["selected_package_id"], c)
        self.manager.delete_resource(c)
        self.assertIsNone(self.game(other)["selected_package_id"])
        self.manager.delete_resource(a)
        self.assertEqual(self.game(other)["selected_package_id"], b)
        self.assertIsNone(self.game(other)["active_package_id"])
