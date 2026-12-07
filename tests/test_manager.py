from contextlib import closing
import errno
import hashlib
from pathlib import Path
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from resourcemgr import migration, transactions
from resourcemgr.filesystem import ManagerError, file_matches, identity
from resourcemgr.service import DuplicateArchive, Manager


class Interrupted(BaseException):
    pass


class ManagerTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.folder = Path(self.scratch.name).resolve()
        self.data = self.folder / "data"
        self.manager = Manager(self.data)
        self.addCleanup(lambda: self.manager.close())
        self.a = self.folder / "配置文件"
        self.b = self.folder / "清单文件"
        self.c = self.folder / "运行目录"
        self.manager.save_settings({"A": str(self.a), "B": str(self.b), "C": str(self.c)})

    def archive(self, entries):
        path = self.folder / "示例.zip"
        with ZipFile(path, "w", ZIP_DEFLATED) as bundle:
            for name, content in entries.items():
                bundle.writestr(name, content)
        return path

    def resource(self):
        return self.manager.dashboard()["resources"][0]

    def reopen(self):
        self.manager.close()
        self.manager = Manager(self.data)

    def test_import_edit_restart_and_restore(self):
        archive = self.archive({
            "configs/甲.LUA": b"config one", "configs/b.lua": b"config two",
            "data/a.manifest": b"manifest one", "data/b.manifest": b"manifest two",
            "readme.txt": b"ignore",
        })
        self.assertEqual(self.manager.import_resource(archive).count, 4)
        package = self.resource()["id"]
        self.assertFalse(self.a.exists())
        self.assertFalse(self.b.exists())
        self.manager.edit(package, "我的配置", "https://example.invalid/package", "备注")
        archive.unlink()
        self.reopen()
        self.assertEqual(self.manager.settings()["A"], str(self.a))
        self.assertEqual(self.resource()["name"], "我的配置")
        self.assertEqual(self.resource()["url"], "https://example.invalid/package")
        self.assertEqual(self.resource()["description"], "备注")
        self.assertEqual(self.resource()["groups"]["A"]["state"], "inactive")
        self.assertEqual(self.manager.install_resource(package).count, 4)
        self.assertEqual(len(list(self.a.iterdir())), 2)
        self.assertEqual(len(list(self.b.iterdir())), 2)
        (self.a / "甲.LUA").unlink()
        self.assertEqual(self.resource()["groups"]["A"]["state"], "partial_missing")
        self.manager.save_settings({"A": str(self.folder / "new-a"), "B": str(self.b), "C": str(self.c)})
        self.assertEqual(self.manager.install_resource(package, ("A",)).count, 2)
        self.assertEqual((self.a / "甲.LUA").read_bytes(), b"config one")
        self.assertEqual(self.manager.install_resource(package).count, 4)
        self.assertFalse((self.folder / "new-a").exists())

    def test_delete_resource_preserves_modified_file(self):
        self.manager.import_resource(self.archive({"first.lua": b"original", "second.manifest": b"second"}))
        record = self.resource()["id"]
        self.manager.install_resource(record)
        (self.a / "first.lua").write_bytes(b"modified")
        self.assertEqual(self.resource()["groups"]["A"]["state"], "changed")
        with self.assertRaises(ManagerError):
            self.manager.delete_resource(record)
        result = self.manager.remove_resource(record, ("A",))
        self.assertEqual(result.count, 0)
        self.assertEqual(result.protected, (str(self.a / "first.lua"),))
        self.manager.delete_resource(record)
        self.assertEqual((self.a / "first.lua").read_bytes(), b"modified")
        self.assertFalse((self.b / "second.manifest").exists())
        self.assertFalse((self.manager.cache / record).exists())
        self.assertEqual(self.manager.dashboard()["resources"], [])

    def test_uninstall_uses_original_paths_and_preserves_other_files(self):
        bundle = self.archive({"root/tool.bin": b"original", "root/settings.ini": b"options"})
        self.assertEqual(self.manager.import_core(bundle).count, 2)
        self.assertEqual(self.manager.install_core().count, 2)
        replacement = self.folder / "new-c"
        replacement.mkdir()
        (replacement / "tool.bin").write_bytes(b"unrelated")
        self.manager.save_settings({"A": str(self.a), "B": str(self.b), "C": str(replacement)})
        path = self.c / "root" / "settings.ini"
        path.rename(path.with_suffix(".backup"))
        path.write_bytes(b"options")  # identical bytes, different file identity
        self.assertEqual(self.manager.dashboard()["core"]["directory"], str(self.c))
        result = self.manager.uninstall_core()
        self.assertEqual(result.count, 1)
        self.assertEqual(result.protected, (str(path),))
        self.assertFalse((self.c / "root" / "tool.bin").exists())
        self.assertTrue(path.exists())
        self.assertTrue(path.with_suffix(".backup").exists())
        self.assertTrue((replacement / "tool.bin").exists())
        self.assertFalse(self.manager.dashboard()["core"]["groups"]["C"]["expected"])
        self.assertTrue(self.manager.dashboard()["core"]["cache_ready"])

    def test_invalid_archive_or_unsafe_target_does_not_publish(self):
        for entries in (
            {"../outside.lua": b"x"}, {"a/b:c.lua": b"x"}, {"a/CON.lua": b"x"},
            {"a/one.lua": b"x", "b/ONE.LUA": b"y"}, {"unused.txt": b"x"},
        ):
            with self.subTest(entries=entries), self.assertRaises(ManagerError):
                self.manager.import_resource(self.archive(entries))
        broken = self.folder / "broken.zip"
        broken.write_bytes(b"not a zip")
        with self.assertRaises(ManagerError):
            self.manager.import_resource(broken)
        self.a.mkdir()
        (self.a / "existing.lua").mkdir()
        (self.a / "existing.lua" / "unrelated.txt").write_bytes(b"keep me")
        self.assertEqual(self.manager.dashboard()["resources"], [])
        self.assertEqual(list(self.manager.cache.iterdir()), [])
        self.manager.import_resource(self.archive({"new.lua": b"x", "existing.lua": b"keep me"}))
        with self.assertRaises(ManagerError):
            self.manager.install_resource(self.resource()["id"])
        self.assertEqual((self.a / "existing.lua" / "unrelated.txt").read_bytes(), b"keep me")
        self.assertFalse((self.a / "new.lua").exists())
        self.assertFalse((self.folder / "outside.lua").exists())
        self.assertFalse(self.resource()["groups"]["A"]["expected"])

    def test_deploy_target_race_preserves_foreign_file_and_rolls_back(self):
        b_target = self.b / "second.manifest"
        original = transactions.move_no_replace

        def add_foreign_file(source, target):
            # This writer acts after the backup decision, immediately before rename.
            if target == b_target:
                target.write_bytes(b"foreign")
            original(source, target)

        self.manager.import_resource(self.archive({"first.lua": b"x", "second.manifest": b"y"}))
        with patch.object(transactions, "move_no_replace", side_effect=add_foreign_file):
            with self.assertRaises(FileExistsError):
                self.manager.install_resource(self.resource()["id"])
        self.assertEqual(list(self.a.iterdir()), [])
        self.assertEqual(list(self.b.iterdir()), [b_target])
        self.assertEqual(b_target.read_bytes(), b"foreign")
        self.assertFalse(self.resource()["groups"]["A"]["expected"])
        self.assertFalse(self.resource()["groups"]["B"]["expected"])

    def test_resource_zip_keeps_business_path_conflict_and_safety_checks(self):
        for entries, error in (
            ({"a/sample.lua": b"x", "a/SAMPLE.LUA": b"y"}, "ZIP 内路径重复或冲突"),
            ({"a/sample.manifest": b"x", "b/SAMPLE.MANIFEST": b"y"}, "分发后文件重名"),
            ({"file.lua": b"x", "file.lua/data.manifest": b"y"}, "ZIP 内目录路径冲突"),
            ({"sample.lua": b"x", "../ignored.txt": b"y"}, "文件路径无法安全使用"),
        ):
            with self.subTest(entries=entries), self.assertRaisesRegex(ManagerError, error):
                self.manager.import_resource(self.archive(entries))

        archive = self.archive({"sample.lua": b"x"})
        link = ZipInfo("ignored.txt")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(archive, "a") as bundle:
            bundle.writestr(link, "sample.lua")
        with self.assertRaisesRegex(ManagerError, "ZIP 含链接或特殊文件"):
            self.manager.import_resource(archive)
        self.assertEqual(self.manager.dashboard()["resources"], [])
        self.assertEqual(list(self.manager.cache.iterdir()), [])
        self.assertEqual(list((self.data / "archives" / "resources").iterdir()), [])

    def test_core_zip_still_rejects_colliding_non_resource_files(self):
        archive = self.archive({"bin/core.dll": b"core", "Docs/guide.png": b"x", "Docs/GUIDE.PNG": b"y"})
        with self.assertRaisesRegex(ManagerError, "ZIP 内路径重复或冲突"):
            self.manager.import_core(archive)

    def test_uninstall_permission_failure_rolls_back(self):
        self.manager.import_core(self.archive({"a.bin": b"a", "b.bin": b"b"}))
        self.manager.install_core()
        original = transactions.move_no_replace

        def fail_second(source, target):
            if source.name == "b.bin":
                raise PermissionError("simulated file lock")
            original(source, target)

        with patch.object(transactions, "move_no_replace", side_effect=fail_second):
            with self.assertRaises(PermissionError):
                self.manager.uninstall_core()
        self.assertEqual(self.manager.dashboard()["core"]["groups"]["C"]["state"], "installed")
        self.assertEqual({item.name for item in self.c.iterdir()}, {"a.bin", "b.bin"})
        self.assertEqual(self.manager.uninstall_core().count, 2)

    @unittest.skipUnless(os.name == "nt", "Windows sharing mode test")
    def test_windows_file_sharing_violation_rolls_back(self):
        import ctypes
        from ctypes import wintypes

        self.manager.import_core(self.archive({"a.bin": b"a", "b.bin": b"b"}))
        self.manager.install_core()
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        open_file.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        # GENERIC_READ, share reads only. A second read is allowed, renaming is blocked.
        handle = open_file(str(self.c / "b.bin"), 0x80000000, 1, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value, ctypes.get_last_error())
        try:
            before = {path.name: identity(path.lstat()) for path in self.c.iterdir()}
            with self.assertRaises(PermissionError):
                self.manager.install_core()
            self.assertEqual({path.name: identity(path.lstat()) for path in self.c.iterdir()}, before)
            with self.assertRaises(PermissionError):
                self.manager.uninstall_core()
            self.assertEqual({path.name for path in self.c.iterdir()}, {"a.bin", "b.bin"})
            self.assertEqual(self.manager.dashboard()["core"]["groups"]["C"]["state"], "installed")
        finally:
            kernel.CloseHandle(handle)
        self.assertEqual(self.manager.uninstall_core().count, 2)

    @unittest.skipUnless(os.name == "nt", "Windows read-only file attribute")
    def test_readonly_target_reports_permission_failure_before_commit(self):
        self.manager.import_resource(self.archive({"locked.lua": b"new"}))
        key = self.resource()["id"]
        self.a.mkdir()
        target = self.a / "locked.lua"
        target.write_bytes(b"original")
        target.chmod(stat.S_IREAD)
        try:
            with self.assertRaises(PermissionError) as raised:
                self.manager.install_resource(key)
            self.assertEqual(raised.exception.filename, str(target))
            self.assertEqual(target.read_bytes(), b"original")
            self.assertEqual(self.manager._roots(key), {})
            self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))
        finally:
            target.chmod(stat.S_IWRITE)

    def test_recovery_of_interrupted_deploy(self):
        original = transactions.move_no_replace

        def interrupt_after_publish(source, target):
            original(source, target)
            raise Interrupted()

        self.manager.import_resource(self.archive({"first.lua": b"x", "second.manifest": b"y"}))
        with patch.object(transactions, "move_no_replace", side_effect=interrupt_after_publish):
            with self.assertRaises(Interrupted):
                self.manager.install_resource(self.resource()["id"])
        self.assertTrue((self.a / "first.lua").exists())
        self.reopen()
        self.assertFalse(self.resource()["groups"]["A"]["expected"])
        self.assertEqual(list(self.a.iterdir()), [])

    def test_recovery_before_and_after_database_commit(self):
        self.manager.import_core(self.archive({"a.bin": b"core"}))
        self.manager.install_core()
        package = self.manager.dashboard()["core"]["id"]
        target = self.c / "a.bin"
        for committed in (False, True):
            with self.assertRaises(Interrupted), self.manager.transactions.operation():
                self.manager.transactions.remove(self.manager._files(package)[0])
                if committed:
                    with self.manager.db:
                        self.manager.db.execute("DELETE FROM package WHERE id = ?", (package,))
                        self.manager.transactions.mark_committed()
                raise Interrupted()
            self.assertFalse(target.exists())
            self.reopen()
            self.assertEqual(target.exists(), not committed)
            self.assertEqual(self.manager.dashboard()["core"] is None, committed)
            self.assertFalse(list(self.c.glob(".resource-manager-*.tmp")))

    def test_symlinked_target_is_rejected(self):
        external = self.folder / "external"
        external.mkdir()
        try:
            os.symlink(external, self.c, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks are unavailable in the current Windows session")
        with self.assertRaises(ManagerError):
            self.manager.import_core(self.archive({"file.bin": b"core"}))
            self.manager.install_core()
        self.assertEqual(list(external.iterdir()), [])

    def test_second_instance_cannot_use_same_data(self):
        with self.assertRaises(ManagerError):
            Manager(self.data)

    def test_unconfigured_import_duplicate_and_group_lifecycle(self):
        self.manager.save_settings(dict.fromkeys(("A", "B", "C"), ""))
        original = self.archive({"a.lua": b"a", "b.manifest": b"b", "c.manifest": b"c"})
        self.manager.import_resource(original)
        duplicate = shutil.copyfile(original, self.folder / "copy.zip")
        with self.assertRaises(DuplicateArchive):
            self.manager.import_resource(duplicate)
        original.unlink()
        key = self.resource()["id"]
        with self.assertRaises(ManagerError):
            self.manager.install_resource(key)
        self.manager.save_settings({"A": str(self.a), "B": str(self.b), "C": ""})
        self.manager.install_resource(key)
        self.manager.remove_resource(key, ("A",))
        (self.b / "b.manifest").unlink()
        self.assertEqual(self.resource()["groups"]["B"]["state"], "partial_missing")
        shutil.rmtree(self.b)
        self.reopen()
        missing = self.resource()["groups"]
        self.assertEqual((missing["A"]["state"], missing["B"]["state"]), ("inactive", "missing"))
        self.assertEqual(self.manager.recover_manifests(key).count, 2)
        self.assertFalse((self.a / "a.lua").exists())
        self.manager.remove_resource(key, ("B",))
        self.assertNotIn(key, self.manager.manifest_deployments())
        self.assertEqual(self.manager.recover_manifests(key).count, 0)
        self.assertEqual(self.manager.install_resource(key, ("A",)).count, 1)

    def test_manifest_recovery_overwrites_external_replacement(self):
        self.manager.import_resource(self.archive({"a.manifest": b"a", "b.manifest": b"b"}))
        key = self.resource()["id"]
        self.manager.install_resource(key)
        (self.b / "a.manifest").write_bytes(b"third party")
        (self.b / "b.manifest").unlink()
        result = self.manager.recover_manifests(key)
        self.assertEqual(result.count, 2)
        self.assertFalse(result.protected)
        self.assertEqual((self.b / "a.manifest").read_bytes(), b"a")
        self.assertEqual((self.b / "b.manifest").read_bytes(), b"b")
        self.assertEqual(self.resource()["groups"]["A"]["state"], "absent")

    def test_install_lua_replaces_same_and_different_files_and_updates_receipt(self):
        self.manager.import_resource(self.archive({"fresh.lua": b"new", "same.lua": b"same",
                                                   "different.lua": b"payload"}))
        package = self.resource()["id"]
        self.a.mkdir()
        (self.a / "same.lua").write_bytes(b"same")
        (self.a / "different.lua").write_bytes(b"foreign")
        same_identity = identity((self.a / "same.lua").lstat())
        self.assertEqual(self.manager.install_resource(package, ("A",)).count, 3)
        self.assertNotEqual(identity((self.a / "same.lua").lstat()), same_identity)
        for row in self.manager._files(package):
            target = self.a / row["relative"]
            self.assertTrue(file_matches(target, row["digest"], row["size"], (row["device"], row["inode"])))
        self.assertEqual(self.resource()["groups"]["A"]["state"], "installed")
        self.assertEqual((self.a / "fresh.lua").read_bytes(), b"new")
        self.assertEqual((self.a / "different.lua").read_bytes(), b"payload")
        (self.a / "different.lua").write_bytes(b"changed after install")
        self.manager.install_resource(package, ("A",))
        self.assertEqual((self.a / "different.lua").read_bytes(), b"payload")
        self.assertEqual(self.resource()["groups"]["A"]["state"], "installed")
        self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))

    def test_manifest_install_overwrites_plain_targets(self):
        self.manager.import_resource(self.archive({"loaded.manifest": b"new", "nested/fresh.manifest": b"new2"}))
        self.b.mkdir()
        (self.b / "loaded.manifest").write_bytes(b"foreign")
        key = self.resource()["id"]
        self.assertEqual(self.manager.install_resource(key, ("B",)).count, 2)
        self.assertEqual((self.b / "loaded.manifest").read_bytes(), b"new")
        self.assertEqual((self.b / "fresh.manifest").read_bytes(), b"new2")

    def test_core_overwrite_creates_nested_directories_and_reinstalls(self):
        archive = self.archive({"existing/file.bin": b"core", "new/child/file.bin": b"child"})
        self.manager.import_core(archive)
        archive.unlink()
        (self.c / "existing").mkdir(parents=True)
        (self.c / "existing" / "file.bin").write_bytes(b"foreign")
        self.assertEqual(self.manager.install_core().count, 2)
        self.assertEqual((self.c / "existing" / "file.bin").read_bytes(), b"core")
        self.assertEqual((self.c / "new" / "child" / "file.bin").read_bytes(), b"child")
        self.assertEqual(self.manager.uninstall_core().count, 2)
        self.assertEqual(self.manager.install_core().count, 2)
        self.assertFalse(list(self.c.rglob(".resource-manager-*.tmp")))

    def test_overwrite_failure_restores_files_identity_and_sqlite(self):
        self.manager.import_resource(self.archive({"first.lua": b"original", "last.manifest": b"prior M"}))
        old = self.resource()["id"]
        self.manager.install_resource(old)
        old_rows = [tuple(row) for row in self.manager._files(old)]
        self.manager.import_resource(self.archive({"first.lua": b"updated", "new.lua": b"created",
                                                  "last.manifest": b"new M"}), game_name="Second game")
        new = self.resource()["id"]
        self.assertNotEqual(old, new)
        original = transactions.move_no_replace
        failed = False

        def fail_last(source, target):
            nonlocal failed
            if target == self.b / "last.manifest" and not failed:
                self.assertTrue((self.a / "new.lua").exists())
                failed = True
                raise OSError(errno.ENOSPC, "simulated write failure")
            original(source, target)

        with patch.object(transactions, "move_no_replace", side_effect=fail_last):
            with self.assertRaises(OSError):
                self.manager.install_resource(new)
        self.assertEqual((self.a / "first.lua").read_bytes(), b"original")
        self.assertEqual((self.b / "last.manifest").read_bytes(), b"prior M")
        self.assertFalse((self.a / "new.lua").exists())
        self.assertEqual([tuple(row) for row in self.manager._files(old)], old_rows)
        self.assertEqual(self.manager._files(new), [])
        self.assertEqual(self.manager._roots(new), {})
        self.assertFalse(list(self.folder.rglob(".resource-manager-*.tmp")))

    def test_restart_recovers_overwrite_at_backup_and_publication_boundaries(self):
        self.manager.import_resource(self.archive({"a.lua": b"publisher"}))
        package = self.resource()["id"]
        self.a.mkdir()
        target = self.a / "a.lua"
        target.write_bytes(b"prior")
        before = identity(target.lstat())
        real_move = transactions.move_no_replace
        for after_publish in (False, True):
            with self.subTest(after_publish=after_publish):
                def interrupted(source, destination):
                    real_move(source, destination)
                    if (destination == target if after_publish else source == target):
                        raise Interrupted()
                with patch.object(transactions, "move_no_replace", side_effect=interrupted):
                    with self.assertRaises(Interrupted):
                        self.manager.install_resource(package)
                self.reopen()
                self.assertEqual(target.read_bytes(), b"prior")
                self.assertEqual(identity(target.lstat()), before)
                self.assertEqual(self.manager._files(package), [])
                self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))

    def test_overwrite_rolls_back_when_sqlite_commit_phase_fails(self):
        self.manager.import_resource(self.archive({"a.lua": b"first"}))
        old = self.resource()["id"]
        self.manager.install_resource(old)
        expected = [tuple(row) for row in self.manager._files(old)]
        self.manager.import_resource(self.archive({"a.lua": b"second"}), game_name="Second game")
        new = self.resource()["id"]
        mark = self.manager.transactions.mark_committed

        def fail_after_sql_updates():
            mark()
            self.assertEqual((self.a / "a.lua").read_bytes(), b"second")
            self.assertEqual(self.manager._files(old), [])
            raise sqlite3.OperationalError("simulated SQLite commit phase error")

        with patch.object(self.manager.transactions, "mark_committed", side_effect=fail_after_sql_updates):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.install_resource(new)
        self.assertEqual((self.a / "a.lua").read_bytes(), b"first")
        self.assertEqual([tuple(row) for row in self.manager._files(old)], expected)
        self.assertEqual(self.manager._files(new), [])
        self.assertEqual(self.manager._roots(new), {})
        self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))

    def test_restart_after_overwrite_commit_keeps_new_owner_and_cleans_backup(self):
        self.manager.import_resource(self.archive({"a.lua": b"first"}))
        old = self.resource()["id"]
        self.manager.install_resource(old)
        target = self.a / "a.lua"
        self.manager.import_resource(self.archive({"a.lua": b"second"}), game_name="Second game")
        new = self.resource()["id"]
        actual_recover = self.manager.transactions.recover

        def interrupt_after_commit():
            if self.manager.db.execute("SELECT 1 FROM operation WHERE committed = 1").fetchone():
                raise Interrupted()
            actual_recover()

        with patch.object(self.manager.transactions, "recover", side_effect=interrupt_after_commit):
            with self.assertRaises(Interrupted):
                self.manager.install_resource(new)
        self.assertTrue(list(self.a.glob(".resource-manager-*.tmp")))
        self.reopen()
        self.assertEqual(target.read_bytes(), b"second")
        self.assertEqual(self.manager._files(old), [])
        row, = self.manager._files(new)
        self.assertEqual(row["digest"], hashlib.sha256(b"second").hexdigest())
        self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))

    def test_abrupt_process_exit_during_overwrite_recovers_on_open(self):
        self.manager.import_resource(self.archive({"a.lua": b"replacement"}))
        package = self.resource()["id"]
        self.a.mkdir()
        target = self.a / "a.lua"
        target.write_bytes(b"foreign before install")
        owner = identity(target.lstat())
        child = """
import os
import sys
from pathlib import Path
from resourcemgr import transactions
from resourcemgr.service import Manager

move = transactions.move_no_replace
def terminate_after_publish(source, destination):
    move(source, destination)
    if destination.name == "a.lua":
        os._exit(91)

manager = Manager(Path(sys.argv[1]))
transactions.move_no_replace = terminate_after_publish
manager.install_resource(sys.argv[2])
"""
        self.manager.close()
        try:
            result = subprocess.run([sys.executable, "-c", child, str(self.data), package],
                                    cwd=Path(__file__).resolve().parents[1], check=False, timeout=12)
            self.assertEqual(result.returncode, 91)
            self.assertEqual(target.read_bytes(), b"replacement")
        finally:
            self.manager = Manager(self.data)
        self.assertEqual(target.read_bytes(), b"foreign before install")
        self.assertEqual(identity(target.lstat()), owner)
        self.assertEqual(self.manager._files(package), [])
        self.assertFalse(list(self.a.glob(".resource-manager-*.tmp")))

    def test_ownership_transfer_preserves_successor_when_old_package_is_removed(self):
        self.manager.import_resource(self.archive({"same.lua": b"one", "one.lua": b"only old"}))
        old = self.resource()["id"]
        self.manager.install_resource(old)
        self.manager.import_resource(self.archive({("SAME.LUA" if os.name == "nt" else "same.lua"): b"two"}),
                                     game_name="Second game")
        new = self.resource()["id"]
        self.manager.install_resource(new)
        groups = {entry["id"]: entry["groups"]["A"]["state"]
                  for entry in self.manager.dashboard()["resources"]}
        self.assertEqual(groups, {old: "partial_install", new: "installed"})
        target = self.a / "same.lua"
        self.assertEqual(target.read_bytes(), b"two")
        self.assertEqual(self.manager.remove_resource(old, ("A",)).count, 1)
        self.manager.delete_resource(old)
        self.assertEqual(target.read_bytes(), b"two")
        self.assertEqual(self.manager.remove_resource(new, ("A",)).count, 1)
        self.assertFalse(target.exists())
        self.assertEqual(self.manager.install_resource(new).count, 1)

    def test_restore_all_uses_current_owner_explicit_restore_can_transfer_back(self):
        self.manager.import_resource(self.archive({"common.manifest": b"one", "old.manifest": b"unique"}))
        old = self.resource()["id"]
        self.manager.install_resource(old)
        self.manager.import_resource(self.archive({"common.manifest": b"two"}), game_name="Second game")
        new = self.resource()["id"]
        self.manager.install_resource(new)
        (self.b / "old.manifest").unlink()
        self.assertEqual(self.manager.recover_manifests(old, owned_only=True).count, 1)
        common = self.b / "common.manifest"
        self.assertEqual(common.read_bytes(), b"two")
        self.assertEqual(self.manager.recover_manifests(old).count, 2)
        self.assertEqual(common.read_bytes(), b"one")
        self.assertEqual(self.resource()["groups"]["B"]["state"], "superseded")
        self.assertEqual(self.manager.remove_resource(new, ("B",)).count, 0)
        self.assertEqual(common.read_bytes(), b"one")

    def test_missing_parent_create_failure_and_file_in_directory_position(self):
        self.manager.import_resource(self.archive({"file.lua": b"config"}))
        key = self.resource()["id"]
        original = Path.mkdir

        def deny_directory(path, *args, **kwargs):
            if path == self.a:
                raise PermissionError(errno.EACCES, "simulated directory permission", str(path))
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", new=deny_directory):
            with self.assertRaises(PermissionError):
                self.manager.install_resource(key)
        self.assertEqual(self.manager._roots(key), {})
        self.a.write_bytes(b"unrelated file at directory path")
        with self.assertRaises(ManagerError):
            self.manager.install_resource(key)
        self.assertEqual(self.a.read_bytes(), b"unrelated file at directory path")

    def test_reusable_core_and_failure_to_replace(self):
        archive = self.archive({"inside/file.bin": b"core"})
        self.manager.import_core(archive)
        archive.unlink()
        for _ in range(2):
            self.assertEqual(self.manager.install_core().count, 1)
            with self.assertRaises(ManagerError):
                self.manager.import_core(archive, replace=True)
            self.assertEqual(self.manager.uninstall_core().count, 1)
        archive.write_bytes(b"bad archive")
        with self.assertRaises(ManagerError):
            self.manager.import_core(archive, replace=True)
        self.reopen()
        self.assertTrue(self.manager.dashboard()["core"]["cache_ready"])
        self.assertEqual(self.manager.install_core().count, 1)

    def test_schema_migration_preserves_ownership_and_makes_backup(self):
        self.manager.import_resource(self.archive({"a.lua": b"a", "b.manifest": b"b"}))
        key = self.resource()["id"]
        self.manager.edit(key, "迁移样本", "https://example.invalid", "说明")
        self.manager.install_resource(key)
        previous = [tuple(row) for row in self.manager._files(key)]
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            db.executescript("""DROP TABLE resource_website; DROP VIEW game_deployer;
                             DROP TABLE game_source; DROP TABLE package_game; DROP TABLE game;
                             DROP TABLE original_archive; DROP TABLE asset_cleanup; DROP TABLE appearance;
                             DROP TABLE payload_file; DROP TABLE deployment; DROP INDEX installed_slot;
                             DROP INDEX resource_archive; ALTER TABLE package DROP COLUMN cache_ready;
                             ALTER TABLE package DROP COLUMN original_name;
                             ALTER TABLE package DROP COLUMN archive_digest; PRAGMA user_version = 0;""")
        with patch.object(migration, "UPGRADE", migration.UPGRADE + "\nINVALID SQL;"):
            with self.assertRaises(ManagerError):
                Manager(self.data)
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertNotIn("archive_digest", {row[1] for row in db.execute("PRAGMA table_info(package)")})
        self.manager = Manager(self.data)
        self.assertEqual(self.resource()["name"], "迁移样本")
        self.assertEqual(self.resource()["description"], "说明")
        self.assertEqual(self.resource()["url"], "https://example.invalid")
        self.assertEqual([tuple(row) for row in self.manager._files(key)], previous)
        self.assertEqual(self.resource()["groups"]["B"]["root"], str(self.b))
        backups = list(self.data.glob("manager.pre-v2-*.sqlite3"))
        self.assertEqual(len(backups), 2)
        for backup in backups:
            with closing(sqlite3.connect(backup)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM installed_file").fetchone()[0], 2)

    def test_original_zips_preserve_bytes_and_rebuild_resource_and_core_cache(self):
        for kind, entries in (
            ("resource", {"config.lua": b"configuration", "data.manifest": b"manifest",
                          "readme.txt": b"not a deployment payload"}),
            ("core", {"bin/core.bin": b"core payload"}),
        ):
            with self.subTest(kind=kind):
                archive = self.archive(entries)
                with ZipFile(archive, "a") as output:
                    output.comment = b"Original bytes include comments"
                original = archive.read_bytes()
                getattr(self.manager, f"import_{kind}")(archive)
                snapshot = self.manager.dashboard()
                entry = snapshot["core"] if kind == "core" else snapshot["resources"][0]
                stored = self.data / entry["archive_path"]
                key = entry["id"]
                self.assertEqual(stored.name, archive.name)
                self.assertEqual(stored.read_bytes(), original)
                self.assertEqual(entry["archive_size"], len(original))
                self.assertEqual(entry["archive_digest"], hashlib.sha256(original).hexdigest())
                self.assertEqual(entry["archive_status"], "已保管")
                archive.unlink()
                shutil.rmtree(self.manager.cache / key)
                if kind == "core":
                    self.assertTrue(self.manager.dashboard()["core"]["installable"])
                    install = self.manager.install_core
                    uninstall = self.manager.uninstall_core
                else:
                    install = lambda: self.manager.install_resource(key)
                    uninstall = lambda: self.manager.remove_resource(key)
                for _ in range(2):
                    self.assertGreater(install().count, 0)
                    self.assertGreater(uninstall().count, 0)
                    self.assertEqual(stored.read_bytes(), original)

    def test_same_filename_keeps_separate_archives_and_failed_import_is_clean(self):
        for content in (b"first", b"second"):
            self.manager.import_resource(self.archive({"config.lua": content}), game_name=content.decode())
        entries = self.manager.dashboard()["resources"]
        first, second = [self.data / entry["archive_path"] for entry in entries]
        self.assertEqual(first.name, second.name)
        self.assertNotEqual(first, second)
        before = {path: path.read_bytes() for path in (first, second)}
        invalid = self.archive({"../outside.lua": b"rejected"})
        with self.assertRaises(ManagerError):
            self.manager.import_resource(invalid)
        staged = set((self.data / "archives" / "resources").glob("*/*.zip"))
        self.assertEqual(staged, set(before))
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(self.manager.db.execute("SELECT COUNT(*) FROM original_archive").fetchone()[0], 2)
        self.assertEqual(self.manager.db.execute("SELECT COUNT(*) FROM asset_cleanup").fetchone()[0], 0)
        self.manager.delete_resource(entries[0]["id"])
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), before[second])

    def test_core_replacement_only_removes_committed_old_archive(self):
        self.manager.import_core(self.archive({"first.bin": b"old"}))
        old = self.manager.dashboard()["core"]
        path = self.data / old["archive_path"]
        original = path.read_bytes()
        self.manager.db.execute(
            """CREATE TRIGGER fail_archive_insert BEFORE INSERT ON original_archive
               BEGIN SELECT RAISE(ABORT, 'simulated database write failure'); END"""
        )
        archive = self.archive({"second.bin": b"new"})
        with self.assertRaises(sqlite3.IntegrityError):
            self.manager.import_core(archive, replace=True)
        self.assertEqual(self.manager.dashboard()["core"]["id"], old["id"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list((self.data / "archives" / "core").glob("*/*.zip")), [path])
        self.manager.db.execute("DROP TRIGGER fail_archive_insert")
        self.manager.import_core(archive, replace=True)
        self.assertFalse(path.exists())
        entry = self.manager.dashboard()["core"]
        self.assertEqual((self.data / entry["archive_path"]).read_bytes(), archive.read_bytes())

    def test_asset_journal_recovers_files_staged_by_interrupted_import(self):
        archive = self.archive({"kept.lua": b"payload"})
        child = """
import os
import sys
from pathlib import Path
from resourcemgr import service

def terminate(*args, **kwargs):
    os._exit(92)

manager = service.Manager(Path(sys.argv[1]))
service.unpack = terminate
manager.import_resource(Path(sys.argv[2]))
"""
        self.manager.close()
        try:
            process = subprocess.run([sys.executable, "-c", child, str(self.data), str(archive)],
                                     cwd=Path(__file__).resolve().parents[1], timeout=12)
            self.assertEqual(process.returncode, 92)
            self.assertTrue(list((self.data / "archives" / "resources").glob("*/*.zip")))
        finally:
            self.manager = Manager(self.data)
        self.assertFalse(list((self.data / "archives" / "resources").iterdir()))
        self.assertFalse(list(self.manager.cache.iterdir()))
        self.assertFalse(self.manager.dashboard()["resources"])

    def test_v2_migration_and_attach_exact_original_with_installed_ownership(self):
        archive = self.archive({"config.lua": b"legacy"})
        original = archive.read_bytes()
        self.manager.import_resource(archive)
        entry = self.resource()
        key = entry["id"]
        self.manager.edit(key, "历史资源", "https://example.invalid", "保留备注")
        self.manager.install_resource(key)
        installed = [tuple(row) for row in self.manager._files(key)]
        stored = self.data / entry["archive_path"]
        stored.unlink()
        stored.parent.rmdir()
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            db.executescript("""DROP TABLE resource_website; DROP TABLE original_archive; DROP TABLE asset_cleanup;
                             DROP TABLE appearance; DROP VIEW game_deployer; DROP TABLE game_source;
                             DROP TABLE package_game; DROP TABLE game;
                             PRAGMA user_version = 2;""")
        self.manager = Manager(self.data)
        self.assertEqual(self.manager.theme(), "light")
        self.assertEqual(self.resource()["archive_status"], "未保留原始 ZIP")
        self.assertTrue(self.resource()["can_attach_archive"])
        self.assertEqual([tuple(row) for row in self.manager._files(key)], installed)
        self.assertEqual(self.manager.install_resource(key).count, 1)
        installed = [tuple(row) for row in self.manager._files(key)]
        mismatched = self.archive({"config.lua": b"other"})
        with self.assertRaises(ManagerError):
            self.manager.attach_archive(key, mismatched)
        self.assertFalse(stored.exists())
        renamed = self.folder / "renamed.zip"
        renamed.write_bytes(original)
        self.manager.attach_archive(key, renamed)
        self.assertEqual(stored.read_bytes(), original)
        self.assertEqual(self.resource()["archive_status"], "已保管")
        self.assertEqual(self.resource()["description"], "保留备注")
        self.assertEqual([tuple(row) for row in self.manager._files(key)], installed)
        self.assertEqual(len(self.manager.dashboard()["resources"]), 1)
        with closing(sqlite3.connect(next(self.data.glob("manager.pre-v3-*.sqlite3")))) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_no_history_digest_blocks_supplement_and_v2_adopts_verified_managed_copy(self):
        self.manager.import_resource(self.archive({"a.lua": b"source"}))
        entry = self.resource()
        key = entry["id"]
        self.manager.close()
        with closing(sqlite3.connect(self.data / "manager.sqlite3")) as db:
            db.executescript("""DROP TABLE resource_website; DROP TABLE original_archive; DROP TABLE asset_cleanup;
                             DROP TABLE appearance; DROP VIEW game_deployer; DROP TABLE game_source;
                             DROP TABLE package_game; DROP TABLE game;
                             PRAGMA user_version = 2;""")
        self.manager = Manager(self.data)
        self.assertEqual(self.resource()["archive_status"], "已保管")
        self.assertEqual(self.resource()["archive_path"], entry["archive_path"])
        with self.manager.db:
            self.manager.db.execute("DELETE FROM original_archive WHERE package_id = ?", (key,))
            self.manager.db.execute("UPDATE package SET archive_digest = NULL WHERE id = ?", (key,))
        with self.assertRaises(ManagerError):
            self.manager.attach_archive(key, self.archive({"a.lua": b"source"}))
        self.assertFalse(self.resource()["can_attach_archive"])
