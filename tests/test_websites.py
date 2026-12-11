from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from resourcemgr import migration
from resourcemgr.filesystem import ManagerError
from resourcemgr.service import Manager
from resourcemgr.websites import website_url


class WebsiteTest(unittest.TestCase):
    def setUp(self):
        build = Path("build").resolve()
        build.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="stage005-", dir=build)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "data"
        self.open_manager()

    def open_manager(self):
        self.manager = Manager(self.data)
        self.addCleanup(self.manager.close)

    def test_validate_and_persist_complete_url(self):
        store = self.manager.websites
        self.assertEqual(store.list(), [])
        first = store.save("  站点 A  ", " example.com:8443/path?q=one%20two&sort=1#notes ", "多行\n说明")
        self.assertEqual(first.name, "站点 A")
        self.assertEqual(first.url, "https://example.com:8443/path?q=one%20two&sort=1#notes")
        updated = store.save("站点 B", "http://[::1]:9000/Index", "更新说明", first.id)
        self.assertEqual(updated.id, first.id)
        self.assertEqual(updated.created_at, first.created_at)
        self.assertEqual((updated.name, updated.url, updated.description),
                         ("站点 B", "http://[::1]:9000/Index", "更新说明"))
        self.manager.close()
        self.open_manager()
        self.assertEqual(self.manager.websites.list(), [updated])

    def test_duplicate_url_and_validation(self):
        store = self.manager.websites
        first = store.save("First", "https://EXAMPLE.com:443", "")
        with self.assertRaisesRegex(ManagerError, "已收藏"):
            store.save("Duplicate", "example.com/", "")
        second = store.save("Second", "example.com/path", "")
        third = store.save("Third", "example.com/path#section", "")
        with self.assertRaisesRegex(ManagerError, "已收藏"):
            store.save("Changed", "https://example.com/path", "", first.id)
        for invalid in ("javascript:alert(1)", "file:///C:/Windows", "data:text/plain,a",
                        "ftp://example.com", "https:///path", "https://example.com:65536",
                        "https://bad..host", "https://exa mple.org", "https://example.com/%zz",
                        "https://[::1]extra", "https://example.com\\folder"):
            with self.subTest(invalid=invalid), self.assertRaises(ManagerError):
                store.save("Invalid", invalid, "")
        with self.assertRaisesRegex(ManagerError, "网站名称"):
            store.save(" ", "https://example.org", "")
        with self.assertRaisesRegex(ManagerError, "网站链接"):
            store.save("Valid name", " ", "")
        self.assertEqual(store.list(), [first, second, third])
        self.assertEqual(website_url("http://localhost:8000/path")[0], "http://localhost:8000/path")
        self.assertEqual(website_url("https://例子.中国:8443/导航#页面")[0], "https://例子.中国:8443/导航#页面")

    def seed_assets(self):
        self.lua = self.root / "deployed-lua"
        self.manifest = self.root / "deployed-manifest"
        self.core = self.root / "deployed-core"
        self.manager.save_settings({"A": str(self.lua), "B": str(self.manifest), "C": str(self.core)})
        self.manager.save_theme("dark")
        archive = self.root / "test-package.zip"
        with ZipFile(archive, "w") as out:
            out.writestr("package.lua", b"deployment")
            out.writestr("package.manifest", b"manifest")
        result = self.manager.import_resource(archive)
        self.manager.edit(self.manager._selected_source(result.game_id), "Package", "https://example.org/source", "note")
        self.manager.install_game(result.game_id)
        core_package = self.root / "core.zip"
        with ZipFile(core_package, "w") as out:
            out.writestr("runtime/core.bin", b"core asset")
        self.manager.import_core(core_package)
        self.manager.install_core()

    def asset_snapshot(self, manager):
        tables = ("game", "package", "package_game", "game_source", "deployment", "installed_file",
                  "original_archive", "payload_file", "settings", "appearance")
        records = {table: [tuple(row) for row in manager.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                   for table in tables}
        files = {path: path.read_bytes() for root in (self.data / "archives", self.data / "payloads",
                                                     self.lua, self.manifest, self.core) for path in root.rglob("*")
                 if path.is_file()}
        return records, files

    def test_delete_is_independent_of_game_assets(self):
        self.seed_assets()
        before = self.asset_snapshot(self.manager)
        website = self.manager.websites.save("Source site", "https://example.org/source", "")
        self.manager.websites.delete(website.id)
        self.assertEqual(self.manager.websites.list(), [])
        self.assertEqual(self.asset_snapshot(self.manager), before)

    def test_v5_migration_backups_rollback_and_reopen(self):
        self.seed_assets()
        before = self.asset_snapshot(self.manager)
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as legacy:
            legacy.executescript("DROP TABLE resource_website; PRAGMA user_version = 5;")
        with patch.object(migration, "WEBSITES", migration.WEBSITES + ("INVALID SQL",)):
            with self.assertRaises(ManagerError):
                Manager(self.data)
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as legacy:
            self.assertEqual(migration.version(legacy), 5)
            self.assertIsNone(legacy.execute(
                "SELECT name FROM sqlite_master WHERE name = 'resource_website'"
            ).fetchone())
        self.open_manager()
        self.assertEqual(migration.version(self.manager.db), migration.VERSION)
        self.assertEqual(self.asset_snapshot(self.manager), before)
        self.assertEqual(self.manager.websites.list(), [])
        self.assertEqual(self.manager.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        backups = list(self.data.glob("manager.pre-v6-*.sqlite3"))
        self.assertEqual(len(backups), 2)
        for path in backups:
            with closing(sqlite3.connect(path)) as backup:
                self.assertEqual(migration.version(backup), 5)
                self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        saved = self.manager.websites.save("Persist", "https://example.net", "")
        self.manager.close()
        self.open_manager()
        self.assertEqual(self.manager.websites.list(), [saved])
        self.assertEqual(len(list(self.data.glob("manager.pre-v6-*.sqlite3"))), len(backups))
