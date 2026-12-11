"""Measure and optionally capture the cloud page rendered by the normal Qt window."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
from sys import path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics, QRawFont
from PySide6.QtWidgets import QApplication, QPushButton, QStyle, QStyleOptionButton, QWidget


ROOT = Path(__file__).resolve().parents[1]
SIZES = ((1920, 991), (1280, 720), (1600, 900), (1920, 1080))
GAME = "北境远征：群岛航路与失落王城完全收藏版特别篇"
ENGLISH = "Expedition Across the Northern Archipelago: Restoration and Complete Collector's Edition"
LONG_ZIP = "manifesthub_Expedition-Across-the-Northern-Archipelago_Restoration_123456_windows_x64.zip"
BASELINE = False
RENDER_DIR = None


class SteamFixture:
    def inspect(self, _directories):
        from resourcemgr.steam_process import STOPPED, SteamState
        return SteamState(STOPPED)


def fixture():
    from resourcemgr.cloud_backup import Asset

    cases = (
        ("resource", "北境远征.zip", "已保管", "done", "file-one"),
        ("resource", LONG_ZIP, "已保管", "new", ""),
        ("save", "北境远征_2026-12-07_第一卷.zip", "已保管", "uploading", ""),
        ("resource", "cyberpunk_2077_resources.zip", "已保管", "failed", ""),
        ("resource", "旧版轨道资源.zip", "缺少原始 ZIP", "unavailable", ""),
        ("save", "slot_0005.zip", "文件缺失", "done", "file-two"),
        ("resource", "The_Island_Story.zip", "已保管", "queued", ""),
        ("resource", "Colony_Automation.zip", "已保管", "queued", ""),
        ("resource", "Ruins-of-Ancient-Kingdom.zip", "大小不符", "missing", ""),
        ("core", "component-bundle.zip", "无法读取", "failed", ""),
        ("database", "steamX-2026-12-07-fixture.sqlite3", "已保管", "new", ""),
    )
    titles = (GAME, ENGLISH, GAME, "赛博朋克 2077", "轨道工程师", "潮汐岛", "海岛物语", "殖民地自动化", "古国遗迹", "", "")
    rows, queue, remote, games = [], [], [], []
    paused = set()
    for index, ((kind, filename, local, cloud, file_id), title) in enumerate(zip(cases, titles)):
        asset = Asset(kind, f"asset-{index}", f"game-{index}" if title else "", 0, title, filename,
                      f"fake/{filename}" if local != "缺少原始 ZIP" else "", 84200000 + index * 200000,
                      f"{index:064x}", "2026-12-07T09:00:00Z")
        rows.append((asset, local))
        if title:
            games.append({"id": asset.game_id, "name": title, "display_name": title})
        if cloud != "new":
            queue.append({"asset_key": asset.key, "file_id": file_id, "status": cloud,
                          "progress": 34800000 if cloud == "uploading" else asset.size if cloud == "done" else 0,
                          "error": "上次连接中断，可以重试。" if cloud == "failed" else "",
                          "payload": json.dumps(asdict(asset))})
        if file_id:
            remote.append({"id": file_id, "name": filename, "appProperties": asset.properties("fixture")})
        if index == 7:
            paused.add(asset.key)
    remote.append({"id": "remote-only", "name": "distant_harbor_remote.zip",
                   "appProperties": {"asset": "remote-only", "size": "4540409", "type": "resource"}})
    return rows, queue, remote, games, paused


def process_until(app, condition):
    limit = monotonic() + 5
    while monotonic() < limit:
        app.processEvents()
        if condition():
            return
        sleep(0.01)
    raise AssertionError("Cloud page did not finish initializing")


class CloudLayoutTest(unittest.TestCase):
    def test_cloud_page_layout(self):
        from resourcemgr.cloud_backup import Queue
        from resourcemgr.ui import CLOUD_PAGE, MainWindow, create_application

        app = QApplication.instance() or create_application()
        previous_font = app.font()
        fonts = []
        if "Microsoft YaHei UI" not in QFontDatabase.families():
            system_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
            for name in ("msyh.ttc", "msyhbd.ttc"):
                if (file := system_fonts / name).is_file():
                    font_id = QFontDatabase.addApplicationFont(str(file))
                    if font_id >= 0:
                        fonts.append(font_id)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(13)
        app.setFont(font)
        self.addCleanup(app.setFont, previous_font)
        for font_id in fonts:
            self.addCleanup(QFontDatabase.removeApplicationFont, font_id)
        face = QRawFont.fromFont(font)
        if RENDER_DIR:
            self.assertTrue(face.supportsCharacter(ord("游")) and face.supportsCharacter(ord("A")), face.familyName())
        build = ROOT / "build"
        build.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix="cloud-layout-", dir=build) as directory:
            data = Path(directory)
            stored = Queue(data)
            stored.prefs({"resource": True, "save": True, "core": True, "automatic": False})
            stored.account("isolated-tests")
            window = MainWindow(data, steam=SteamFixture(), catalog=False)
            try:
                window.show()
                cloud = window.cloud_ui
                process_until(app, lambda: window.ready and cloud.loaded)
                window.nav.button(CLOUD_PAGE).click()
                window.nav.button(CLOUD_PAGE).setFocus()
                process_until(app, lambda: not cloud.future)
                prefs = cloud.queue.prefs()
                local, queue, remote, games, paused = fixture()
                with patch.object(cloud, "current_rows", return_value=queue):
                    self.check_page(app, window, cloud, local, remote, games, paused)
                self.assertEqual(cloud.queue.prefs(), prefs)
                self.assertEqual(cloud.queue.account(), "isolated-tests")
                self.assertFalse(cloud.vault.load().get("authorization"))
            finally:
                window.close()
                app.processEvents()

    def check_page(self, app, window, cloud, local, remote, games, paused):
        view = cloud.view
        window.snapshot["games"] = games
        cloud.local, cloud.remote = local, remote
        cloud.connected = "isolated-tests"
        cloud.root_id = "fixture-folder"
        cloud.paused_uploads.update(paused)
        view.connection("已连接", "steamx.fixture@example.test", {"usage": str(14645899100), "limit": str(5 * 1024**4)})
        cloud.update_buttons()
        for theme in ("light", "dark"):
            window.set_theme(theme)
            scale = round(window.devicePixelRatio() * 100)
            for width, height in SIZES:
                if BASELINE and (theme, width, height) != ("light", *SIZES[0]):
                    continue
                with self.subTest(theme=theme, scale=scale, size=(width, height)):
                    window.resize(width, height)
                    app.processEvents()
                    if not BASELINE:
                        self.assertEqual((window.width(), window.height()), (width, height))
                        view.fit_tables()
                        app.processEvents()
                        self.check_geometry(view, window)
                    if RENDER_DIR:
                        screenshot = RENDER_DIR / f"{theme}-{width}x{height}-{scale}.png"
                        self.assertTrue(window.grab().save(str(screenshot)))
                    first, action = view.assets.columnWidth(0), view.assets.columnWidth(5)
                    if RENDER_DIR:
                        print(f"{theme} {width}x{height} {scale}% name={first} action={action} "
                              f"viewport={view.assets.viewport().width()}x{view.assets.viewport().height()} "
                              f"table_top={view.assets.mapTo(view, view.assets.rect().topLeft()).y()}", flush=True)

        if BASELINE:
            return
        self.check_actions_and_filter(app, window, cloud)
        self.check_narrow_table(app, view)
        view.tabs.setCurrentIndex(1)
        app.processEvents()
        self.assertGreater(view.tasks.rowCount(), 0)
        self.assertGreaterEqual(view.tasks.columnWidth(5), 94)
        view.tabs.setCurrentIndex(2)
        app.processEvents()
        view.diagnostics_toggle.click()
        self.assertTrue(view.verify_button.isVisible())
        if RENDER_DIR:
            view.tabs.setCurrentIndex(1)
            window.resize(1280, 720)
            app.processEvents()
            view.fit_tables()
            app.processEvents()
            self.assertEqual(view.tasks.horizontalScrollBar().maximum(), 0)
            self.assertTrue(window.grab().save(str(RENDER_DIR / f"tasks-1280x720-{scale}.png")))
            window.resize(850, 530)
            view.tabs.setCurrentIndex(0)
            app.processEvents()
            view.fit_tables()
            app.processEvents()
            self.assert_button_fits(view.assets, 0)
            self.assertGreaterEqual(view.capacity.contentsRect().width(),
                                    view.capacity.fontMetrics().horizontalAdvance(view.capacity.text()))
            self.assertTrue(window.grab().save(str(RENDER_DIR / f"minimum-850x530-{scale}.png")))

    def check_geometry(self, view, window):
        table, header = view.assets, view.assets.horizontalHeader()
        self.assertEqual(table.rowCount(), 12)
        self.assertGreaterEqual(table.columnWidth(5), 94)
        self.assertLessEqual(table.columnWidth(0), table.viewport().width() * 0.46)
        self.assertEqual(table.horizontalScrollBar().maximum(), 0)
        self.assertGreaterEqual(table.height(), view.height() * 0.52)
        self.assertLessEqual(view.connection_panel.height(), 110)
        self.assertLessEqual(view.overview_panel.height(), 64)
        self.assertEqual(view.connection_state.text(), "已连接")
        self.assertFalse(view.drive_logo.pixmap().isNull())
        self.assertTrue(view.capacity_bar.isVisible())
        self.assertTrue(view.location.isVisible())
        self.assertIn("共 12 项资产 · 显示 12 项 · 已选 0 项", window.status_meta.text())
        self.assertEqual(window.status_message.text(), "正在上传 1 项")
        self.assertGreaterEqual(view.connection_details.y(), view.manage.geometry().bottom())
        self.assertGreater(view.capacity.width(), 215)
        top_controls = (view.drive_logo, view.connection_state, view.account, view.manage)
        for previous, next_widget in zip(top_controls, top_controls[1:]):
            self.assertLess(previous.geometry().right(), next_widget.geometry().left())
        header_font = QFont(header.font())
        header_font.setWeight(QFont.Weight.DemiBold)
        for column in range(table.columnCount()):
            label = table.horizontalHeaderItem(column)
            self.assertGreaterEqual(table.columnWidth(column), QFontMetrics(header_font).horizontalAdvance(label.text()) + 18)
            expected = Qt.AlignmentFlag.AlignLeft if not column else Qt.AlignmentFlag.AlignHCenter
            self.assertTrue(label.textAlignment() & expected)
        for row in range(table.rowCount()):
            self.assert_button_fits(table, row)
            for column in (1, 2, 3, 4):
                item = table.item(row, column)
                self.assertGreaterEqual(table.columnWidth(column), table.fontMetrics().horizontalAdvance(item.text()) + 16)
                self.assertTrue(item.textAlignment() & Qt.AlignmentFlag.AlignHCenter)
        self.assertEqual(table.item(0, 0).text(), GAME)
        self.assertEqual(table.item(1, 0).text(), ENGLISH)
        self.assertIn(LONG_ZIP, table.item(1, 0).toolTip())
        self.assertIn("上传中 41%", table.item(2, 4).text())
        self.assertEqual(table.item(4, 3).text(), "缺少原始 ZIP")
        self.assertEqual(table.item(7, 4).text(), "已暂停")
        self.assertEqual(view.stats["queue"][1].text(), "2")

    def assert_button_fits(self, table, row):
        header = table.horizontalHeader()
        button = table.cellWidget(row, 5).findChild(QPushButton)
        position = button.mapTo(table.viewport(), button.rect().topLeft())
        visual = QRect(position, button.size())
        left, width = header.sectionViewportPosition(5), table.columnWidth(5)
        self.assertGreaterEqual(visual.left(), left + 4)
        self.assertLessEqual(visual.right(), left + width - 4)
        self.assertGreaterEqual(button.width(), max(button.sizeHint().width(), button.minimumSizeHint().width()))
        option = QStyleOptionButton()
        button.initStyleOption(option)
        contents = button.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, button)
        extra = 8 if button.menu() else 0
        self.assertGreaterEqual(contents.width(), button.fontMetrics().horizontalAdvance(button.text()) + extra)
        self.assertLessEqual(button.height(), table.rowHeight(row))

    def check_actions_and_filter(self, app, window, cloud):
        view = cloud.view
        table = view.assets
        expected = ["下载", "上传", "详情", "重试上传", "详情", "下载",
                    "详情", "继续上传", "详情", "详情", "上传", "下载"]
        self.assertEqual([table.cellWidget(row, 5).findChild(QPushButton).text() for row in range(table.rowCount())], expected)
        with patch.object(cloud, "upload_asset") as upload:
            table.cellWidget(1, 5).findChild(QPushButton).click()
            upload.assert_called_once_with("resource", "asset-1")
        table.selectRow(1)
        self.assertIn("已选 1 项", window.status_meta.text())
        view.search.setText("Northern Archipelago")
        app.processEvents()
        self.assertEqual(table.rowCount(), 1)
        self.assertIn("显示 1 项", window.status_meta.text())
        view.kind.setCurrentIndex(view.kind.findData("save"))
        self.assertEqual(table.rowCount(), 0)
        self.assertIn("显示 0 项", window.status_meta.text())
        view.kind.setCurrentIndex(0)
        view.search.clear()

    def check_narrow_table(self, app, view):
        table = view.assets
        table.setFixedWidth(535)
        app.processEvents()
        view.fit_tables()
        app.processEvents()
        scrollbar = table.horizontalScrollBar()
        self.assertTrue(scrollbar.isVisible())
        self.assertGreater(scrollbar.maximum(), 0)
        scrollbar.setValue(scrollbar.maximum())
        app.processEvents()
        header = table.horizontalHeader()
        self.assertLessEqual(header.sectionViewportPosition(5) + table.columnWidth(5), table.viewport().width())
        self.assert_button_fits(table, 0)
        table.setMinimumWidth(0)
        table.setMaximumWidth(QWidget().maximumWidth())
        app.processEvents()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--render-dir", type=Path)
    parser.add_argument("--baseline", type=Path)
    options = parser.parse_args()
    RENDER_DIR = options.render_dir.resolve() if options.render_dir else None
    if RENDER_DIR:
        RENDER_DIR.mkdir(parents=True, exist_ok=True)
    if options.baseline:
        BASELINE = True
        path.insert(0, str(options.baseline.resolve()))
    else:
        path.insert(0, str(ROOT))
    unittest.main(argv=[__file__], verbosity=2)
