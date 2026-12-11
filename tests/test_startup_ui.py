"""Startup theme, library phase, footer, and window placement."""

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from resourcemgr.library_view import GAME, GameModel, StatusDelegate, cover_span
from resourcemgr.service import Manager, read_persisted_theme
from resourcemgr.theme import apply_theme, token
from resourcemgr.ui import MainWindow, create_application, default_window_size, minimum_window_size
from tests.test_core_lifecycle import FakeSteam


ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "_tmp" / "stage013" / "ui-startup-audit" / "screenshots"
LONG_NAME = "Warhammer 40,000：行商浪人"


def sample_game():
    group = {
        "state": "installed", "label": "已安装", "count": 1, "root": "D:/games",
        "counts": {"ok": 1}, "expected": True, "abnormal": False,
    }
    return {
        "id": "g1", "name": LONG_NAME, "display_name": LONG_NAME,
        "official_name": LONG_NAME, "english_name": "Warhammer 40,000: Rogue Trader",
        "appid": 2186680, "packages": [], "groups": {"A": group, "B": group},
        "mixed": False, "save_status": "路径未知", "save_tip": "",
        "selected_package_id": None, "active_package_id": None, "cover_ref": "",
    }


class StartupUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or create_application()

    def setUp(self):
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        self.directory = TemporaryDirectory(prefix="startup-ui-", dir=build)
        self.data = Path(self.directory.name)
        self.windows = []

    def tearDown(self):
        for window in self.windows:
            window.actions.clear()
            window.pending_monitor = 0
            if window.future is None:
                window.current = None
            window.close()
            self.app.processEvents()
        apply_theme(self.app, "light")
        self.directory.cleanup()

    def open_window(self, **kwargs):
        window = MainWindow(self.data, steam=FakeSteam(), catalog=False, **kwargs)
        self.windows.append(window)
        return window

    def wait_until(self, condition, timeout=5):
        limit = monotonic() + timeout
        while monotonic() < limit:
            self.app.processEvents()
            if condition():
                return
            sleep(0.01)
        self.fail("timed out waiting for the window")

    def save_shot(self, window, name):
        SHOTS.mkdir(parents=True, exist_ok=True)
        self.assertTrue(window.grab().save(str(SHOTS / name)), name)

    def test_saved_dark_theme_is_applied_before_show(self):
        manager = Manager(self.data)
        manager.save_theme("dark")
        manager.close()
        self.assertEqual(read_persisted_theme(self.data), "dark")
        apply_theme(self.app, "light")
        window = self.open_window()
        self.assertEqual(self.app.property("steamxTheme"), "dark")
        self.assertEqual(window.theme, "dark")
        self.assertEqual(window.appearance.currentData(), "dark")
        self.assertIn(token("window"), self.app.styleSheet())
        window.show()
        self.app.processEvents()
        self.assertEqual(window.palette().color(QPalette.ColorRole.Window).name(), token("window"))
        self.wait_until(lambda: window.ready and window.future is None)
        self.assertEqual(self.app.property("steamxTheme"), "dark")
        self.assertEqual(window.palette().color(QPalette.ColorRole.Window).name(), "#212a35")
        window.model.replace([sample_game()])
        window.table.set_library_phase("ready")
        window.resize(min(1160, window.screen().availableGeometry().width() - 16), 680)
        self.app.processEvents()
        self.save_shot(window, "dark-long-name.png")

    def test_saved_light_theme_replaces_a_dark_application(self):
        manager = Manager(self.data)
        manager.save_theme("light")
        manager.close()
        apply_theme(self.app, "dark")
        window = self.open_window()
        self.assertEqual(window.theme, "light")
        self.assertEqual(self.app.property("steamxTheme"), "light")
        self.assertEqual(window.appearance.currentData(), "light")
        window.show()
        self.wait_until(lambda: window.ready and window.future is None)
        self.assertEqual(window.palette().color(QPalette.ColorRole.Window).name(), "#f3f6fa")
        self.save_shot(window, "light-library.png")

    def test_missing_database_defaults_to_light(self):
        self.assertEqual(read_persisted_theme(self.data), "light")

    def test_loading_is_not_presented_as_an_empty_library(self):
        started, release = Event(), Event()
        original = Manager.dashboard

        def blocked(manager, mode="full"):
            started.set()
            self.assertTrue(release.wait(15))
            return original(manager, mode)

        try:
            with patch.object(Manager, "dashboard", blocked):
                window = self.open_window()
                window.show()
                self.assertTrue(started.wait(5))
                self.app.processEvents()
                self.assertEqual(window.table.library_phase, "loading")
                self.assertIn("游戏库正在加载", window.table.overlay.text())
                self.assertIn("正在读取本地游戏和资源包记录", window.table.overlay.text())
                self.assertNotIn("导入 ZIP", window.table.overlay.text())
                self.assertNotIn("0 个游戏", window.status_meta.text())
                window.search.setText("战锤")
                window.show_page(4)
                window.show_page(0)
                self.app.processEvents()
                self.assertIn("游戏库正在加载", window.table.overlay.text())
                self.assertNotIn("没有符合条件", window.table.overlay.text())
                self.save_shot(window, "loading.png")
            release.set()
            self.wait_until(lambda: window.ready and window.future is None)
        finally:
            release.set()
        self.assertEqual(window.table.library_phase, "empty")
        self.assertIn("没有符合条件的游戏", window.table.overlay.text())
        self.assertIn("0 个游戏", window.status_meta.text())
        window.search.clear()
        self.app.processEvents()
        self.assertIn("导入 ZIP", window.table.overlay.text())
        self.save_shot(window, "empty-library.png")

    def test_failed_read_keeps_the_error_and_can_retry(self):
        original = Manager.dashboard
        state = {"failed": False}

        def flaky(manager, mode="full"):
            if not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("disk I/O error")
            return original(manager, mode)

        with patch.object(Manager, "dashboard", flaky):
            window = self.open_window()
            window.show()
            self.wait_until(lambda: window.future is None and window.table.library_phase == "error")
        self.assertFalse(window.ready)
        self.assertIn("disk I/O error", window.table.overlay.text())
        self.assertIn("刷新状态", window.table.overlay.text())
        self.assertNotIn("导入 ZIP", window.table.overlay.text())
        self.assertEqual(window.status_meta.text(), "游戏记录读取失败")
        self.assertTrue(window.refresh_button.isEnabled())
        self.save_shot(window, "library-error.png")
        window.refresh_button.click()
        self.wait_until(lambda: window.ready and window.future is None)
        self.assertEqual(window.table.library_phase, "empty")
        self.assertIn("0 个游戏", window.status_meta.text())

    def test_footer_keeps_frequent_actions_and_manifest_menu(self):
        window = self.open_window()
        window.show()
        self.wait_until(lambda: window.ready and window.future is None)
        labels = [button.text() for button in (
            window.install_selected, window.uninstall_selected, window.backup_selected,
        )]
        self.assertEqual(labels, ["安装所选", "卸载所选", "备份所选存档"])
        self.assertFalse(hasattr(window, "recover_selected"))
        self.assertFalse(hasattr(window, "recover_all"))
        active = {
            "id": "pack",
            "groups": {
                "A": {"count": 0, "state": "absent", "expected": False},
                "B": {"count": 2, "state": "missing", "expected": True, "label": "文件丢失"},
            },
        }
        commands = [text for text, *_ in window.file_commands("B", active, active, False)]
        self.assertIn("恢复 Manifest", commands)
        self.save_shot(window, "footer-three-actions.png")

    def test_long_name_keeps_row_height_cover_and_tooltip(self):
        model = GameModel()
        model.replace([sample_game()])
        index = model.index(0, GAME)
        self.assertIn(LONG_NAME, index.data(Qt.ItemDataRole.DisplayRole))
        self.assertIn(LONG_NAME, index.data(Qt.ItemDataRole.ToolTipRole))
        self.assertEqual(StatusDelegate(None).sizeHint(QStyleOptionViewItem(), index).height(), 70)
        self.assertEqual(cover_span(420), 120)
        self.assertLess(cover_span(220), 120)
        self.assertGreater(cover_span(220), 0)
        self.assertLess(cover_span(90), 64)

    def test_default_window_uses_the_work_area(self):
        desktop = default_window_size(QRect(0, 0, 1280, 680))
        self.assertGreaterEqual(desktop[0], 1100)
        self.assertLessEqual(desktop[0], 1200)
        self.assertGreaterEqual(desktop[1], 650)
        self.assertLessEqual(desktop[1], 680)
        small = default_window_size(QRect(0, 0, 800, 500))
        self.assertLessEqual(small[0], 784)
        self.assertLessEqual(small[1], 484)
        large = default_window_size(QRect(0, 0, 1920, 1040))
        self.assertGreater(large[0], 1200)
        self.assertLess(large[0], 1920)
        self.assertLess(large[1], 1040)
        self.assertEqual(minimum_window_size(QRect(0, 0, 1920, 1080)), (850, 530))
        self.assertLessEqual(minimum_window_size(QRect(0, 0, 800, 500))[0], 792)

    def test_window_position_is_restored_and_kept_on_screen(self):
        window = self.open_window()
        window.show()
        self.wait_until(lambda: window.ready and window.future is None)
        area = window.screen().availableGeometry()
        width = min(1040, max(860, area.width() - 80))
        height = min(640, max(540, area.height() - 80))
        origin_x, origin_y = area.x() + 24, area.y() + 24
        window.showNormal()
        window.resize(width, height)
        window.move(origin_x, origin_y)
        self.app.processEvents()
        window.close()
        self.windows.remove(window)
        restored = self.open_window()
        restored.show()
        self.wait_until(lambda: restored.ready and restored.future is None)
        self.assertTrue(restored._placement_visible())
        self.assertLess(abs(restored.width() - width), 8)
        self.assertLess(abs(restored.height() - height), 8)
        self.assertLess(abs(restored.x() - origin_x), 8)
        self.assertLess(abs(restored.y() - origin_y), 40)

        restored.move(-40000, -40000)
        restored._save_window_state()
        restored.close()
        self.windows.remove(restored)
        corrected = self.open_window()
        corrected.show()
        self.wait_until(lambda: corrected.ready and corrected.future is None)
        self.assertTrue(corrected._placement_visible())
        screen = corrected.screen() or self.app.primaryScreen()
        area = screen.availableGeometry()
        self.assertGreaterEqual(corrected.frameGeometry().right(), area.left())
        self.assertLessEqual(corrected.frameGeometry().left(), area.right())

    def test_maximized_state_is_restored_without_being_forced(self):
        window = self.open_window()
        window.show()
        self.wait_until(lambda: window.ready and window.future is None)
        self.assertFalse(window.isMaximized())
        window.showMaximized()
        self.app.processEvents()
        self.assertTrue(window.isMaximized())
        window.close()
        self.windows.remove(window)
        again = self.open_window()
        again.show()
        self.app.processEvents()
        self.wait_until(lambda: again.ready and again.future is None)
        self.assertTrue(again.isMaximized())
        again.showNormal()
        self.app.processEvents()
        self.assertFalse(again.isMaximized())


if __name__ == "__main__":
    unittest.main()
