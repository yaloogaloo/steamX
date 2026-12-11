from pathlib import Path
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from resourcemgr.core_lifecycle import close_core, enable_core
from resourcemgr.filesystem import ManagerError
from resourcemgr.service import Manager
from resourcemgr.steam_process import RUNNING, STOPPED, UNKNOWN, SteamProcess, SteamState


class FakeSteam:
    def __init__(self, *, running=False):
        self.client = SteamState(RUNNING, Path.cwd() / "fixture" / "steam.exe", ("test", "exe"), (123,))
        self.state = self.client if running else SteamState(STOPPED)
        self.events = []
        self.exit_error = self.file_error = self.start_error = None
        self.on_exit = self.on_start = lambda: None

    def inspect(self, _directories):
        return self.state

    def exit(self, client):
        assert client == self.client
        self.events.append("exit")
        self.on_exit()
        if self.exit_error:
            raise ManagerError(self.exit_error)
        self.state = SteamState(STOPPED)

    def stopped(self, client):
        return client == self.client and self.state.status == STOPPED

    def wait_files(self, paths):
        self.events.append("release")
        if self.file_error:
            raise ManagerError(f"{self.file_error}：{paths[0]}")

    def start(self, client):
        assert client == self.client
        self.events.append("start")
        self.on_start()
        if self.start_error:
            raise ManagerError(self.start_error)
        self.state = self.client


class CoreLifecycleTest(unittest.TestCase):
    def setUp(self):
        build = Path("build").resolve()
        build.mkdir(exist_ok=True)
        folder = TemporaryDirectory(prefix="stage006-", dir=build)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.manager = Manager(self.root / "data")
        self.addCleanup(self.manager.close)
        self.deploy = self.root / "component"
        self.manager.save_settings({"A": "", "B": "", "C": str(self.deploy)})
        self.first, self.second = self.deploy / "one.bin", self.deploy / "two.bin"
        source = self.root / "core.zip"
        with ZipFile(source, "w") as archive:
            archive.writestr(self.first.name, b"core1")
            archive.writestr(self.second.name, b"core2")
        self.manager.import_core(source)

    def open_and_close(self, steam, progress=lambda *_: None):
        return close_core(self.manager, steam, steam.state, progress)

    def test_enable_and_close_when_steam_is_stopped(self):
        steam = FakeSteam()
        self.assertIn("已开启", enable_core(self.manager)[0])
        self.first.unlink()
        self.assertIn("已关闭", self.open_and_close(steam)[0])
        self.assertFalse(self.second.exists())
        self.assertEqual(steam.events, [])
        self.assertEqual(self.manager.core_deployment()[1:], ({}, []))

    def test_order_verify_before_client_restart_and_keep_assets(self):
        steam = FakeSteam(running=True)
        enable_core(self.manager)
        paths = [path for area in ("payloads", "archives") for path in (self.manager.data / area).rglob("*")
                 if path.is_file()]
        before = {path: path.read_bytes() for path in paths}
        core = dict(self.manager._core())

        def verify():
            self.assertFalse(self.first.exists())
            self.assertFalse(self.second.exists())
            self.assertEqual(self.manager.core_deployment()[1:], ({}, []))
            self.assertFalse(self.manager.core_transaction_pending())

        steam.on_start = verify
        stages = []
        real_remove = self.manager.uninstall_core

        def remove(**kwargs):
            steam.events.append("remove")
            return real_remove(**kwargs)

        with patch.object(self.manager, "uninstall_core", side_effect=remove):
            message, problems = self.open_and_close(steam, lambda text, _: stages.append(text))
        self.assertEqual(problems, [])
        self.assertIn("重新启动", message)
        self.assertEqual(steam.events, ["exit", "release", "remove", "start"])
        self.assertEqual(stages, ["正在退出 Steam……", "正在等待文件释放……", "正在关闭核心组件……",
                                  "正在核验组件状态……", "正在重新启动 Steam……"])
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertEqual(dict(self.manager._core()), core)

    def test_unknown_or_changed_client_and_exit_timeout_preserve_deployment(self):
        enable_core(self.manager)
        steam = FakeSteam(running=True)
        saved = self.manager.core_deployment()
        expected = steam.state
        steam.state = SteamState(UNKNOWN, detail="启动路径无法核验")
        with self.assertRaisesRegex(ManagerError, "启动路径无法核验"):
            close_core(self.manager, steam, expected, lambda *_: None)
        steam.state = steam.client
        with self.assertRaisesRegex(ManagerError, "状态或启动路径已变化"):
            close_core(self.manager, steam, SteamState(STOPPED), lambda *_: None)
        steam.exit_error = "正常退出超时"
        with self.assertRaisesRegex(ManagerError, "正常退出超时"):
            self.open_and_close(steam)
        self.assertEqual(steam.events, ["exit"])
        self.assertTrue(self.manager.core_deployment_intact(saved))

    def test_locked_file_reports_path_and_recovers_running_state(self):
        enable_core(self.manager)
        steam = FakeSteam(running=True)
        steam.file_error = "仍被占用"
        with self.assertRaises(ManagerError) as error:
            self.open_and_close(steam)
        self.assertIn(str(self.first), str(error.exception))
        self.assertEqual(steam.events, ["exit", "release", "start"])
        self.assertEqual(steam.state.status, RUNNING)
        self.assertTrue(self.first.is_file())

    def test_partial_removal_rollback_and_incomplete_rollback(self):
        enable_core(self.manager)
        steam = FakeSteam(running=True)
        saved = self.manager.core_deployment()
        real_remove = self.manager.transactions.remove

        def fail_second(item):
            if item["relative"] == "two.bin":
                raise PermissionError("second file locked")
            real_remove(item)

        steam.on_start = lambda: self.assertTrue(self.manager.core_deployment_intact(saved))
        with patch.object(self.manager.transactions, "remove", side_effect=fail_second):
            with self.assertRaisesRegex(ManagerError, "Steam 已恢复运行"):
                self.open_and_close(steam)
        self.assertEqual(steam.events, ["exit", "release", "start"])
        steam.events.clear()

        def block_recovery(item):
            if item["relative"] == "two.bin":
                self.first.write_bytes(b"foreign")
                raise PermissionError("second file locked again")
            real_remove(item)

        with patch.object(self.manager.transactions, "remove", side_effect=block_recovery):
            with self.assertRaisesRegex(ManagerError, "文件回滚尚未完成"):
                self.open_and_close(steam)
        self.assertEqual(steam.events, ["exit", "release"])
        self.assertTrue(self.manager.core_transaction_pending())
        self.first.unlink()
        self.manager.transactions.recover()

    def test_start_failure_reports_component_closed(self):
        enable_core(self.manager)
        steam = FakeSteam(running=True)
        steam.start_error = "启动超时"
        message, problems = self.open_and_close(steam)
        self.assertEqual(message, "核心组件已关闭，Steam 启动失败")
        self.assertIn("启动超时", problems[0])
        self.assertEqual(self.manager.core_deployment()[1:], ({}, []))
        self.assertEqual(steam.state.status, STOPPED)

    def test_core_archive_attachment_and_replacement_after_close(self):
        enable_core(self.manager)
        self.open_and_close(FakeSteam())
        key = self.manager._core()["id"]
        archive = self.manager.archives.path(self.manager.archives.receipt(key)["path"])
        moved = self.root / "original-copy.zip"
        archive.rename(moved)
        archive.parent.rmdir()
        with self.manager.db:
            self.manager.db.execute("DELETE FROM original_archive WHERE package_id = ?", (key,))
        self.manager.attach_archive(key, moved)
        self.assertEqual(archive.read_bytes(), moved.read_bytes())
        replacement = self.root / "replacement.zip"
        with ZipFile(replacement, "w") as output:
            output.writestr("new-core.bin", b"replacement")
        self.manager.import_core(replacement, replace=True)
        enable_core(self.manager)
        self.assertFalse(self.first.exists())
        self.assertEqual((self.deploy / "new-core.bin").read_bytes(), b"replacement")

    def test_verified_path_and_native_requests_with_mocked_processes(self):
        from unittest.mock import Mock

        target = self.root / "steam.exe"
        target.write_bytes(b"isolated path identity fixture")
        processes = [(123, target)]
        api = Mock()
        api.processes.side_effect = lambda: list(processes)
        steam = SteamProcess()

        def launch(command, **_options):
            processes[:] = [] if command[-1] == "-shutdown" else [(124, target)]

        with (patch.object(steam, "_api", return_value=api),
              patch("resourcemgr.steam_process._registry_paths", return_value=()),
              patch("resourcemgr.steam_process.subprocess.Popen", side_effect=launch) as process):
            if os.name != "nt":
                self.skipTest("Win32 launch flags")
            self.assertEqual(steam.inspect((str(self.root / "unrelated"),)).status, RUNNING)
            self.assertEqual(steam.inspect((str(self.root.parent / "other"),)).status, UNKNOWN)
            client = steam.inspect((str(self.root),))
            self.assertEqual(client.executable, target)
            steam.exit(client)
            self.assertTrue(steam.stopped(client))
            steam.start(client)
            self.assertEqual([call.args[0] for call in process.call_args_list],
                             [[str(target), "-shutdown"], [str(target)]])
            processes.clear()
            fresh = self.root / "new.exe"
            fresh.write_bytes(b"changed")
            fresh.replace(target)
            with self.assertRaisesRegex(ManagerError, "启动文件已变化"):
                steam.start(client)
            self.assertEqual(process.call_count, 2)

    @unittest.skipUnless(os.name == "nt", "Win32 file sharing check")
    def test_native_delete_access_uses_isolated_file_handle(self):
        import ctypes

        enable_core(self.manager)
        api = SteamProcess()._api()
        handle = api.kernel.CreateFileW(str(self.first), 0x80000000, 1, None, 3, 0, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        try:
            self.assertFalse(api.delete_access(self.first))
        finally:
            api.kernel.CloseHandle(handle)
        self.assertTrue(api.delete_access(self.first))


if __name__ == "__main__":
    unittest.main()
