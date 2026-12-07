"""Exercise the live Qt window and its Windows watchers with disposable ZIP files."""

from argparse import ArgumentParser
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from zipfile import ZipFile

from PySide6.QtCore import QItemSelectionModel, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QFont, QFontMetrics, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QTextEdit

from resourcemgr.game_dialogs import Assignment
from resourcemgr.library_view import APPID, ENTRY, LUA, MANIFEST, PACKAGES, SAVE, SOURCE_LABEL, StatusDelegate
from resourcemgr.ui import MainWindow, PAGES, SETTINGS_PAGE, WEBSITE_PAGE, create_application
from resourcemgr.service import Manager
from resourcemgr.save_dialogs import DiscoveryDialog, SaveDialog, SaveResponse
from resourcemgr.save_backup import validate_bundle
from resourcemgr.save_manifest import SaveManifest
from resourcemgr.save_paths import Discovery, SavePath
from resourcemgr.steam_metadata_page import SteamReceipt, SteamSearchDialog
from resourcemgr.theme import token
from resourcemgr.website_page import SITE, WebsiteDialog
from tests.test_core_lifecycle import FakeSteam
from tests.test_steam_metadata import Catalog, CYBER, ELDEN, WONDERS
from tests.test_game_saves import SAMPLE
from tests.legacy_save_paths import WindowsSavePaths


def make_archive(path, entries):
    with ZipFile(path, "w") as output:
        for name, content in entries.items():
            output.writestr(name, content)
    return path


def wait_until(condition, label, timeout=6.0):
    start = monotonic()
    while monotonic() - start < timeout:
        QApplication.processEvents()
        if condition():
            return monotonic() - start
        sleep(0.015)
    raise AssertionError(f"Timed out: {label}")


def simulate_qt_drop(window, paths, point=None, *, before_release=None, accepted=True):
    # Event-level regression. The native Explorer gesture is a separate test.
    payload = QMimeData()
    payload.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    values = Qt.DropAction.CopyAction, payload, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    point = point or QPoint(34, 46)
    enter = QDragEnterEvent(point, *values)
    QApplication.sendEvent(window.table.viewport(), enter)
    assert enter.isAccepted() and window.table.drag_active
    if before_release:
        before_release()
        QApplication.sendEvent(window.table.viewport(), QDragMoveEvent(point, *values))
    release = QDropEvent(QPointF(point), *values)
    QApplication.sendEvent(window.table.viewport(), release)
    assert release.isAccepted() == accepted and not window.table.drag_active


def select_row(window, row, *, add=False):
    flags = QItemSelectionModel.SelectionFlag
    index = window.proxy.index(row, 0) if isinstance(row, int) else row
    window.table.selectionModel().select(index, (flags.Select if add else flags.ClearAndSelect) | flags.Rows)


def menu_commands(menu):
    commands = {}
    for item in menu.actions():
        submenu = item.menu()
        if submenu:
            assert not any(nested.menu() for nested in submenu.actions()), item.text()
            commands.update(menu_commands(submenu))
        elif not item.isSeparator():
            assert item.isEnabled(), item.text()
            commands[item.text()] = item
    return commands


def assert_menu_at_screen_edge(window, row):
    available = window.screen().availableGeometry()
    menu = window.row_actions(row)
    try:
        resources = menu.actions()[0]
        assert resources.text() == "资源包管理" and not resources.icon().isNull()
        submenu = resources.menu()
        menu.popup(available.bottomRight())
        wait_until(menu.isVisible, "edge menu opens")
        assert available.contains(menu.geometry()), (available, menu.geometry())
        assert menu.palette().window().color().name() == token("surface")
        menu.setActiveAction(resources)
        QTest.keyClick(menu, Qt.Key.Key_Right)
        wait_until(submenu.isVisible, "edge submenu opens with keyboard")
        assert available.contains(submenu.geometry()), (available, submenu.geometry())
        assert submenu.geometry().left() < menu.geometry().left()
        assert available.contains(submenu.actionGeometry(submenu.actions()[-1]).translated(submenu.pos()))
    finally:
        menu.close()
        menu.deleteLater()


def assert_layout(window, *, pages=(0, 1, SETTINGS_PAGE)):
    for size in ((850, 530), (1080, 680), (1260, 780)):
        window.resize(*size)
        for page, controls in (
            (0, [window.table, window.install_selected, window.uninstall_selected, window.recover_selected,
                 window.recover_all, window.backup_selected, window.search, window.refresh_button]),
            (1, [window.core_install, window.core_uninstall, window.core_replace, window.core_refresh]),
            (SETTINGS_PAGE, [*window.settings_fields.values(), window.save, window.appearance]),
        ):
            if page not in pages:
                continue
            window.show_page(page)
            QApplication.processEvents()
            panel = window.pages.currentWidget()
            for control in controls:
                assert control.isVisible(), (size, page, control)
                origin = control.mapTo(panel, QPoint())
                assert origin.x() >= 0 and origin.y() >= 0
                assert origin.x() + control.width() <= panel.width()
                assert origin.y() + control.height() <= panel.height()
                assert control.width() >= 30 and control.height() >= 26
                if callable(getattr(control, "text", None)) and control not in window.settings_fields.values():
                    assert control.fontMetrics().horizontalAdvance(control.text()) + 10 <= control.width(), (
                        size, page, control.text(), control.width()
                    )
            if page == 0:
                assert window.table.header().length() <= window.table.viewport().width()


def run(root, output, layout_only):
    lua, manifest, core = [root / name for name in ("lua", "manifest", "core")]
    steam = FakeSteam()
    window = MainWindow(root / "data", steam=steam, catalog=False)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "startup")
    assert window.theme == "light" and QApplication.instance().property("steamxTheme") == "light"
    window.audit.setInterval(60_000)  # Watcher tests must succeed without periodic polling.
    window.show_page(SETTINGS_PAGE)
    for slot, path in zip(("A", "B", "C"), (lua, manifest, core)):
        window.settings_fields[slot].setText(str(path))
    window.save.click()
    wait_until(lambda: window.snapshot["settings"]["A"] == str(lua), "settings")

    fixtures = [
        make_archive(root / "界面主题.zip", {"theme.lua": b"theme", "theme.manifest": b"manifest"}),
        make_archive(root / "基础词库.zip", {"lex1.manifest": b"one", "lex2.manifest": b"two"}),
        make_archive(root / "辅助配置.zip", {"helpers.lua": b"helpers", "helpers.manifest": b"extra"}),
        make_archive(root / "快捷配置.zip", {"shortcuts.lua": b"shortcut"}),
    ]
    duplicate = Path(shutil.copyfile(fixtures[0], root / "duplicate.zip"))
    invalid = root / "invalid.zip"
    invalid.write_bytes(b"invalid ZIP")
    window.show_page(0)
    notices = []
    def accept_dialog(dialog):
        assert not dialog.shared.isChecked()
        assert len(dialog.assignments()) == 6
        return dialog.DialogCode.Accepted

    with (patch.object(window, "show_import_result", side_effect=notices.append),
          patch("resourcemgr.ui.AssignmentDialog.exec", new=accept_dialog)):
        simulate_qt_drop(window, [fixtures[0], invalid, *fixtures[1:], duplicate])
        wait_until(lambda: window.model.rowCount() == 4 and bool(notices), "batch import")
    assert "跳过 1" in window.status_message.text()
    assert "invalid.zip" in notices[0].problems[0]
    assert len(notices[0].assignments) == 4
    assert not lua.exists() and not manifest.exists()
    for path in fixtures + [duplicate]:
        path.unlink()

    def entry(name):
        return next(item for item in window.snapshot["resources"] if item["name"] == name)

    def state(name, slot):
        return entry(name)["groups"][slot]["state"]

    window.search.setText("辅助")
    assert window.proxy.rowCount() == 1
    window.search.clear()
    window.table.selectAll()
    window.install_selected.click()
    wait_until(lambda: state("基础词库", "B") == "installed" and state("辅助配置", "B") == "installed",
               "batch install")
    assert (lua / "theme.lua").read_bytes() == b"theme"
    window.remove_group(entry("界面主题"), "A")
    wait_until(lambda: state("界面主题", "A") == "inactive", "Lua off")
    assert state("界面主题", "B") == "installed"
    window.install_entries([entry("界面主题")], ("A",))
    wait_until(lambda: state("界面主题", "A") == "installed", "Lua on")
    window.remove_group(entry("界面主题"), "A")
    window.remove_group(entry("辅助配置"), "B")
    wait_until(lambda: state("辅助配置", "B") == "inactive", "Manifest off")

    settings = window.settings_fields["B"]
    settings.setText(str(root / "new-manifest-destination"))
    window.save.click()
    wait_until(lambda: window.snapshot["settings"]["B"] == settings.text(), "retarget settings")
    assert str(manifest) in window.watcher.directories()
    (manifest / "lex1.manifest").unlink()
    first_drop = wait_until(lambda: state("基础词库", "B") == "partial_missing", "watch single file", 5)
    window.search.setText("词库")
    window.table.selectAll()
    window.recover_selected.click()
    wait_until(lambda: state("基础词库", "B") == "installed", "selected recovery")
    window.search.clear()
    shutil.rmtree(manifest)
    directory_drop = wait_until(lambda: state("基础词库", "B") == state("界面主题", "B") == "missing",
                                "watch directory deletion", 5)
    window.filter.setCurrentIndex(window.filter.findData("abnormal"))
    assert window.proxy.rowCount() == 2
    assert all(window.proxy.index(i, 0).data(ENTRY)["groups"]["B"]["abnormal"]
               for i in range(window.proxy.rowCount()))
    window.filter.setCurrentIndex(window.filter.findData("all"))
    window.show_page(0)
    if not layout_only:
        assert window.grab().save(str(output / "manifest-missing.png"))
    window.recover_all.click()
    wait_until(lambda: state("基础词库", "B") == state("界面主题", "B") == "installed",
               "recover entire directory")
    assert (manifest / "lex1.manifest").is_file()
    assert not (manifest / "helpers.manifest").exists()
    assert not (lua / "theme.lua").exists()
    assert str(manifest) in window.watcher.directories()
    if not layout_only:
        assert window.grab().save(str(output / "resource-library.png"))
        assert window.grab().save(str(output / "manifest-restored.png"))
    (manifest / "lex2.manifest").unlink()
    after_restore = wait_until(lambda: state("基础词库", "B") == "partial_missing", "watch rearmed", 5)
    external = manifest / "replacement.tmp"
    external.write_bytes(b"foreign replacement")
    external.replace(manifest / "theme.manifest")
    wait_until(lambda: state("界面主题", "B") == "changed", "watch replacement", 5)
    print(f"T208/T209/T212: file={first_drop:.2f}s directory={directory_drop:.2f}s rearmed={after_restore:.2f}s")

    runtime = make_archive(root / "运行组件.zip", {"runtime/base.bin": b"core", "runtime/options.cfg": b"ok"})
    window.show_page(1)
    with patch("resourcemgr.ui.QFileDialog.getOpenFileName", return_value=(str(runtime), "")):
        window.core_import.click()
        wait_until(lambda: window.snapshot["core"] and window.snapshot["core"]["cache_ready"], "core imported")
    runtime.unlink()
    assert not core.exists()
    if not layout_only:
        assert window.grab().save(str(output / "core-cached.png"))
    for cycle in range(2):
        window.core_install.click()
        wait_until(lambda: window.snapshot["core"]["groups"]["C"]["state"] == "installed", f"core install {cycle+1}")
        assert (core / "runtime" / "base.bin").read_bytes() == b"core"
        if not layout_only:
            assert window.grab().save(str(output / ("core-installed.png" if cycle == 0 else "core-reinstalled.png")))
        if cycle == 0:
            window.core_uninstall.click()
            wait_until(lambda: window.future is None and not window.core_closing, "core close")
            assert window.snapshot["core"]["groups"]["C"]["state"] == "inactive"
            assert "已关闭" in window.core_status.text() and "未运行" in window.steam_status.text()
            assert not (core / "runtime" / "base.bin").exists()
            assert window.snapshot["core"]["cache_ready"]
            if not layout_only:
                assert window.grab().save(str(output / "core-uninstalled.png"))

    assert_layout(window)
    print(f"T201/T218: Windows platform={QApplication.platformName()} windowDPR={window.devicePixelRatio():.2f}; 3 sizes")
    window.resize(1080, 680)
    window.show_page(SETTINGS_PAGE)
    QApplication.processEvents()
    if not layout_only:
        assert window.grab().save(str(output / "settings.png"))

    window.show_page(0)
    window.search.setText("辅助")
    select_row(window, 0)
    chosen = window.selected()[0]["id"]
    protected_archive = root / "data" / entry("辅助配置")["archive_path"]
    original = protected_archive.read_bytes()
    # Direct control signals only. Explorer and human visual checks are separate.
    window.uninstall_selected.click()
    wait_until(lambda: state("辅助配置", "A") == "inactive", "single uninstall")
    assert window.search.text() == "辅助" and window.selected()[0]["id"] == chosen
    assert protected_archive.read_bytes() == original
    window.search.setText("主题")
    select_row(window, 0)
    window.install_selected.click()
    wait_until(lambda: state("界面主题", "A") == "installed", "reinstall before batch")
    window.search.setText("主题")
    select_row(window, 0)
    window.search.clear()
    window.table.selectAll()
    selected_before = {item["id"] for item in window.selected()}
    window.uninstall_selected.click()
    wait_until(lambda: all(not group["expected"] for item in window.snapshot["resources"]
                          for group in item["groups"].values()), "batch uninstall")
    assert {item["id"] for item in window.selected()} == selected_before
    assert window.search.text() == ""
    assert protected_archive.read_bytes() == original
    assert not (lua / "helpers.lua").exists()
    assert not (manifest / "theme.manifest").exists()

    # Populate the existing model for selection/scroll tests without changing DB state.
    window.audit.stop()
    window.debounce.stop()
    window.pending_monitor = 0
    wait_until(lambda: window.future is None, "freeze live watch for synthetic view")
    records = window.snapshot
    sample = records["games"][0]
    expanded = [{**sample, "id": f"game-{index}", "name": f"颜色检查 {index}",
                 "packages": [{**sample["packages"][0], "id": f"package-{index}",
                               "game_id": f"game-{index}"}]} for index in range(40)]
    window.render({**records, "games": expanded}, False)
    window.search.setText("颜色")
    select_row(window, 24)
    selected = window.selected()[0]["id"]
    vertical = window.table.verticalScrollBar()
    vertical.setValue(vertical.maximum() // 2)
    position = vertical.value()
    assert position > 0
    window.render(window.snapshot, False)
    assert vertical.value() == position and window.selected()[0]["id"] == selected
    manager_before = window.manager
    light_style = QApplication.instance().styleSheet()
    window.show_page(SETTINGS_PAGE)
    window.appearance.setCurrentIndex(window.appearance.findData("dark"))
    assert window.theme == "dark"
    assert light_style != QApplication.instance().styleSheet()
    wait_until(lambda: window.future is None, "persist theme")
    window.show_page(0)
    assert window.search.text() == "颜色" and vertical.value() == position
    assert window.selected()[0]["id"] == selected and window.manager is manager_before
    assert window.proxy.index(24, 0).data(ENTRY)["packages"][0]["id"] == selected
    window.render(records, False)
    window.audit.start()
    window.search.clear()
    window.search.setText("基础词库")
    select_row(window, 0)
    window.install_selected.click()
    wait_until(lambda: state("基础词库", "B") == "installed", "setup for offline disappearance")
    current_manifest = root / "new-manifest-destination"
    window.search.clear()
    assert_layout(window)
    window.close()
    shutil.rmtree(current_manifest)
    reopened = MainWindow(root / "data", steam=FakeSteam(), catalog=False)
    reopened.show()
    wait_until(lambda: reopened.ready and reopened.future is None, "reopen")
    assert reopened.snapshot["core"]["groups"]["C"]["state"] == "installed"
    assert reopened.snapshot["core"]["cache_ready"]
    assert reopened.theme == "dark" and reopened.appearance.currentData() == "dark"
    after = {item["name"]: item["groups"] for item in reopened.snapshot["resources"]}
    assert after["界面主题"]["A"]["state"] == "inactive"
    assert after["基础词库"]["B"]["state"] == "missing"
    assert reopened.snapshot["settings"]["B"] == str(root / "new-manifest-destination")
    reopened.close()
    print("Qt MIME drop, watch/recovery, core cache, themes/selection/scroll and quick uninstall: PASS")


def run_game_library(root):
    window = MainWindow(root / "library-data", steam=FakeSteam(), catalog=False)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "game library startup")
    window.audit.setInterval(60_000)
    lua, manifest = root / "library-lua", root / "library-manifest"
    window.settings_fields["A"].setText(str(lua))
    window.settings_fields["B"].setText(str(manifest))
    window.save_settings()
    wait_until(lambda: window.future is None, "game library settings")
    first = make_archive(root / "First.zip", {"shared.lua": b"a", "first.manifest": b"1"})
    second = make_archive(root / "Second.zip", {"shared.lua": b"b", "second.manifest": b"2"})
    third = make_archive(root / "Third.zip", {"third.manifest": b"3"})
    invalid = root / "Broken.zip"
    invalid.write_bytes(b"not a ZIP")

    def idle(label):
        wait_until(lambda: window.future is None, label)

    def game(name):
        return next(entry for entry in window.snapshot["games"] if entry["name"] == name)

    def row(name):
        return next(window.proxy.index(i, 0) for i in range(window.proxy.rowCount())
                    if window.proxy.index(i, 0).data(ENTRY)["name"] == name)

    def package(parent, name):
        return next(window.proxy.index(i, 0, parent) for i in range(window.proxy.rowCount(parent))
                    if window.proxy.index(i, 0, parent).data(ENTRY)["name"] == name)

    def file_columns(index):
        return index.siblingAtColumn(LUA).data(), index.siblingAtColumn(MANIFEST).data()

    def commands(index):
        menu = window.row_actions(index)
        menu.deleteLater()
        return menu_commands(menu)

    def accept_new(dialog):
        field = dialog.fields[0][1]
        assert field.value() == Assignment(game_name="First")
        field.name.setText("Example game")
        return dialog.DialogCode.Accepted

    with patch("resourcemgr.ui.AssignmentDialog.exec", new=accept_new):
        simulate_qt_drop(window, [first])
    idle("import with explicit new game")
    example = row("Example game")
    assert window.proxy.rowCount(example) == 0
    assert example.siblingAtColumn(PACKAGES).data() == "1"
    single = window.row_actions(example)
    assert [item.text() for item in single.actions()] == [
        "资源包管理", "安装 Lua", "安装 Manifest", "存档管理…", "编辑游戏名称",
    ]
    assert {"安装资源包", "移动资源包…", "删除本地资源包…", "查看资源包详情 / 编辑"} <= menu_commands(single).keys()
    single.deleteLater()
    with patch.object(window, "details") as details:
        window.open_details(example)
        details.assert_called_once_with(game("Example game")["packages"][0])
    select_row(window, example)
    window.install_selected.click()
    idle("install from single game row")
    assert (lua / "shared.lua").read_bytes() == b"a"
    window.filter.setCurrentIndex(window.filter.findData("installed"))
    assert row("Example game").isValid()
    window.filter.setCurrentIndex(window.filter.findData("all"))
    window.uninstall_selected.click()
    idle("uninstall from single game row")
    assert not (lua / "shared.lua").exists()
    window.filter.setCurrentIndex(window.filter.findData("inactive"))
    assert row("Example game").isValid()
    window.filter.setCurrentIndex(window.filter.findData("all"))

    with patch("resourcemgr.ui.AssignmentDialog.exec", side_effect=AssertionError("row must assign directly")):
        simulate_qt_drop(window, [second], window.table.visualRect(example).center())
    idle("drop onto game")
    example = row("Example game")
    assert window.proxy.rowCount(example) == 2 and not window.table.isExpanded(example)
    window.open_details(example)
    assert window.table.isExpanded(example)
    first_row = window.proxy.index(1, 0, example)
    select_row(window, first_row)
    assert [entry["name"] for entry in window.selected()] == ["First"]
    window.table.collapse(example)
    assert [entry["name"] for entry in window.selected()] == ["First"]
    window.table.expand(example)
    select_row(window, example, add=True)
    assert [entry["name"] for entry in window.selected()] == ["Second", "First"]
    second_row = window.proxy.index(0, 0, example)
    QApplication.processEvents()
    radio = StatusDelegate.radio_rect(window.table.visualRect(second_row)).center()
    assert window.table.indexAt(radio) == second_row
    selected_before = {index.data(ENTRY)["id"] for index in window.table.selectionModel().selectedRows(0)}
    QTest.mouseClick(window.table.viewport(), Qt.MouseButton.LeftButton, pos=radio)
    idle("select source radio")
    assert {index.data(ENTRY)["id"] for index in window.table.selectionModel().selectedRows(0)} == selected_before
    assert game("Example game")["selected_package_id"] == second_row.data(ENTRY)["id"]
    assert second_row.data(SOURCE_LABEL) == "待安装" and first_row.data(SOURCE_LABEL) == "备用"
    assert second_row.data(Qt.ItemDataRole.DisplayRole) == second.name
    assert file_columns(first_row) == file_columns(second_row) == ("未安装", "未安装")
    assert not (lua / "shared.lua").exists()
    with patch.object(window, "show_problems") as warning:
        window.install_selected.click()
        warning.assert_called_once()
    assert not (lua / "shared.lua").exists()
    with patch.object(window, "show_problems") as warning:
        select_row(window, second_row)
        select_row(window, first_row, add=True)
        window.install_selected.click()
        warning.assert_called_once()
    spare = commands(first_row)
    assert set(spare) == {"选为部署来源", "查看资源包详情 / 编辑", "移动资源包…",
                          "移动所选资源包（2）…", "删除本地资源包…"}
    assert {"安装资源包", "安装 Lua", "安装 Manifest"} <= commands(second_row).keys()
    select_row(window, example)
    select_row(window, second_row, add=True)
    window.install_selected.click()
    idle("install selected source only from parent with matching child")
    assert (lua / "shared.lua").read_bytes() == b"b"
    assert not (manifest / "first.manifest").exists()
    assert (manifest / "second.manifest").is_file()
    assert game("Example game")["groups"]["A"]["state"] == "installed"
    assert second_row.data(SOURCE_LABEL) == "正在使用"
    assert file_columns(second_row) == file_columns(example) == ("已安装", "已安装")
    assert first_row.data(SOURCE_LABEL) == "备用"
    assert file_columns(first_row) == ("未安装", "未安装")
    assert "未安装" in first_row.siblingAtColumn(LUA).data(Qt.ItemDataRole.ToolTipRole)
    assert {"移除 Lua", "移除 Manifest", "卸载资源包"} <= commands(second_row).keys()
    assert "安装 Lua" not in commands(example) and "安装 Manifest" not in commands(example)
    (lua / "shared.lua").write_bytes(b"external change")
    window.refresh()
    wait_until(lambda: file_columns(example)[0] == "文件已变更", "active Lua external change")
    repair = commands(example)
    assert {"重新安装 Lua", "移除 Lua"} <= repair.keys()
    repair["重新安装 Lua"].trigger()
    idle("repair active Lua from game menu")
    assert (lua / "shared.lua").read_bytes() == b"b"

    window.remove_group(second_row.data(ENTRY), "A")
    idle("remove active Lua")
    assert file_columns(example) == file_columns(second_row) == ("未安装", "已安装")
    (manifest / "second.manifest").unlink()
    wait_until(lambda: file_columns(example) == ("未安装", "文件丢失"), "active Manifest externally removed")
    assert file_columns(second_row) == ("未安装", "文件丢失")
    assert file_columns(first_row) == ("未安装", "未安装")
    recovery = commands(example)
    assert {"恢复 Manifest", "重新安装 Manifest", "移除 Manifest"} <= recovery.keys()
    recovery["恢复 Manifest"].trigger()
    idle("recover active Manifest from game menu")
    assert not (manifest / "first.manifest").exists()
    (manifest / "second.manifest").unlink()
    wait_until(lambda: file_columns(example)[1] == "文件丢失", "active Manifest removed again")
    select_row(window, example)
    window.recover_selected.click()
    idle("recover only active Manifest")
    assert file_columns(example) == file_columns(second_row) == ("未安装", "已安装")
    assert not (lua / "shared.lua").exists()
    assert (manifest / "second.manifest").is_file() and not (manifest / "first.manifest").exists()

    radio = StatusDelegate.radio_rect(window.table.visualRect(first_row)).center()
    QTest.mouseClick(window.table.viewport(), Qt.MouseButton.LeftButton, pos=radio)
    idle("select original source without changing files")
    assert (manifest / "second.manifest").is_file() and not (manifest / "first.manifest").exists()
    assert "待切换" in example.data()
    assert first_row.data(SOURCE_LABEL) == "待切换" and second_row.data(SOURCE_LABEL) == "正在使用"
    assert file_columns(first_row) == ("未安装", "未安装")
    assert file_columns(second_row) == file_columns(example) == ("未安装", "已安装")
    assert {"切换来源并安装 Manifest", "移除 Manifest"} <= commands(example).keys()
    assert "切换来源并安装 Manifest" in commands(first_row)
    assert "切换来源并安装 Manifest" not in commands(second_row)
    select_row(window, example)
    with patch.object(window, "confirm_source_change", return_value=True) as confirmation:
        window.install_selected.click()
        idle("switch to first source")
        confirmation.assert_called_once()
    assert (lua / "shared.lua").read_bytes() == b"a"
    assert (manifest / "first.manifest").is_file() and not (manifest / "second.manifest").exists()
    assert first_row.data(SOURCE_LABEL) == "正在使用" and second_row.data(SOURCE_LABEL) == "备用"
    assert file_columns(first_row) == file_columns(example) == ("已安装", "已安装")
    assert file_columns(second_row) == ("未安装", "未安装")
    select_row(window, example)
    window.uninstall_selected.click()
    idle("uninstall active source from parent")
    assert not (lua / "shared.lua").exists()
    assert first.is_file() and second.is_file()
    assert first_row.data(SOURCE_LABEL) == "待安装" and file_columns(first_row) == ("未安装", "未安装")

    with patch("resourcemgr.ui.AssignmentDialog.exec", side_effect=AssertionError("child drop must use its parent")):
        simulate_qt_drop(window, [third], window.table.visualRect(first_row).center())
    idle("drop onto child")
    assert len(game("Example game")["packages"]) == 3
    manifest_only = package(row("Example game"), "Third")
    assert file_columns(manifest_only) == ("不包含", "未安装")
    commands(manifest_only)["选为部署来源"].trigger()
    idle("choose Manifest-only pack from its submenu")
    assert "安装 Manifest" in commands(manifest_only)
    assert "安装 Lua" not in commands(manifest_only)
    assert "安装 Lua" not in commands(row("Example game"))
    commands(package(row("Example game"), "First"))["选为部署来源"].trigger()
    idle("restore selected source for batch regression")
    second_extra = make_archive(root / "Second extra.zip", {"x.lua": b"x"})
    third_extra = make_archive(root / "Third extra.zip", {"y.lua": b"y"})
    notices = []

    def accept_shared(dialog):
        dialog.shared.setChecked(True)
        dialog.fields[0][1].name.setText("Shared group")
        return dialog.DialogCode.Accepted

    with (patch.object(window, "show_import_result", side_effect=notices.append),
          patch("resourcemgr.ui.AssignmentDialog.exec", new=accept_shared)):
        blank = QPoint(34, window.table.viewport().height() - 4)
        assert not window.table.indexAt(blank).isValid()
        simulate_qt_drop(window, [invalid, second_extra, third_extra], blank)
        idle("shared assignment after one ZIP fails")
    assert len(game("Shared group")["packages"]) == 2 and len(notices) == 1
    assert len(notices[0].problems) == 1 and {target for _, target in notices[0].assignments} == {"Shared group"}
    assert len(window.snapshot["games"]) == 2

    select_row(window, row("Example game"))
    select_row(window, row("Shared group"), add=True)
    window.install_selected.click()
    idle("batch install once per selected game")
    assert (lua / "shared.lua").read_bytes() == b"a"
    assert (lua / "x.lua").is_file() and not (lua / "y.lua").exists()
    assert not (manifest / "second.manifest").exists() and not (manifest / "third.manifest").exists()
    window.uninstall_selected.click()
    idle("batch uninstall")

    resets = []
    window.model.modelReset.connect(lambda: resets.append(True))
    example = row("Example game")
    window.table.collapse(example)
    window.search.setText("Third")
    assert window.proxy.rowCount() == 2
    example = row("Example game")
    assert window.table.isExpanded(example) and window.proxy.rowCount(example) == 1
    select_row(window, example)
    assert [entry["name"] for entry in window.selected()] == ["Third"]
    window.search.clear()
    assert not window.table.isExpanded(row("Example game"))
    window.filter.setCurrentIndex(window.filter.findData("multiple"))
    assert window.proxy.rowCount() == 2
    window.table.expand(row("Example game"))
    window.table.expand(row("Shared group"))
    select_row(window, window.proxy.index(0, 0, row("Example game")))
    selected = window.selected()[0]["id"]
    window.refresh()
    idle("refresh expanded groups")
    assert not resets and window.filter.currentData() == "multiple"
    assert window.table.isExpanded(row("Example game")) and window.table.isExpanded(row("Shared group"))
    assert [entry["id"] for entry in window.selected()] == [selected]

    shared_id = game("Shared group")["id"]
    to_move = game("Example game")["packages"][:2]

    def move(manager):
        for package in to_move:
            manager.move_resource(package["id"], game_id=shared_id)
        return "Moved", []

    window.filter.setCurrentIndex(window.filter.findData("all"))
    window.submit("Move", move)
    idle("move between games")
    assert window.proxy.rowCount(row("Example game")) == 0
    assert row("Example game").siblingAtColumn(PACKAGES).data() == "1"
    assert window.proxy.rowCount(row("Shared group")) == 4
    assert window.table.isExpanded(row("Shared group"))
    assert [entry["id"] for entry in window.selected()] == [selected]
    assert not resets
    last = make_archive(root / "Fourth.zip", {"z.lua": b"z"})

    def accept_existing(dialog):
        field = dialog.fields[0][1]
        field.mode.setCurrentIndex(1)
        field.existing.setEditText("Example game")
        assert field.value() == Assignment(game_id=game("Example game")["id"])
        return dialog.DialogCode.Accepted

    with (patch("resourcemgr.ui.QFileDialog.getOpenFileNames", return_value=([str(last)], "")),
          patch("resourcemgr.ui.AssignmentDialog.exec", new=accept_existing)):
        window.import_button.click()
    idle("import through chooser into existing game")
    assert window.proxy.rowCount(row("Example game")) == 2

    long_name = "历史备用包-" + ("资源包名称-A" * 20)
    legacy_first = make_archive(root / "Legacy first.zip", {"legacy.lua": b"old", "old.manifest": b"a"})
    legacy_second = make_archive(root / "Legacy second.zip", {"legacy.lua": b"new", "new.manifest": b"b"})

    def legacy_mix(manager):
        key = manager.import_resource(legacy_first, game_name="Legacy game").game_id
        manager.install_game(key)
        manager.import_resource(legacy_second, game_id=key)
        second_id = next(entry["id"] for entry in manager.dashboard()["resources"]
                         if entry["game_id"] == key and entry["name"] == "Legacy second")
        manager.edit(second_id, long_name, "", "")
        manager._deploy(second_id, ("A", "B"))  # Isolated fixture for legacy mixed deployment.
        return "Historical fixture ready", []

    window.submit("Set up historical mixed deployment", legacy_mix)
    idle("historical fixture")
    legacy = row("Legacy game")
    window.table.expand(legacy)
    QApplication.processEvents()
    legacy_old = package(legacy, "Legacy first")
    legacy_new = package(legacy, long_name)
    assert file_columns(legacy) == ("待整理来源", "待整理来源")
    assert file_columns(legacy_old) == ("已被覆盖", "已安装")
    assert file_columns(legacy_new) == ("已安装", "已安装")
    assert legacy_old.data(SOURCE_LABEL) == legacy_new.data(SOURCE_LABEL) == "旧版部署"
    assert long_name in legacy_new.data(Qt.ItemDataRole.ToolTipRole)
    for index in (legacy, legacy_old, legacy_new):
        visible = commands(index)
        assert "整理来源…" in visible
        assert not any(name.startswith(("安装", "卸载", "移除", "恢复", "重新安装")) for name in visible)

    actual_widths = [window.table.columnWidth(column) for column in range(APPID, 7)]
    for theme in ("light", "dark"):
        window.set_theme(theme)
        QApplication.processEvents()
        assert_menu_at_screen_edge(window, legacy)
        assert window.table.visualRect(legacy).height() == 70
        for index in (legacy_old, legacy_new):
            assert window.table.visualRect(index).height() == 41
        assert window.proxy.columnCount() == 7
        assert [window.table.columnWidth(column) for column in range(APPID, 7)] == actual_widths
        assert window.table.header().length() <= window.table.viewport().width()
        cell = window.table.visualRect(legacy_new)
        font = window.table.font()
        source_font = QFont(font)
        source_font.setPixelSize(11)
        elided, name_rect, tag = StatusDelegate.package_name_layout(
            cell, long_name, legacy_new.data(SOURCE_LABEL), QFontMetrics(font), QFontMetrics(source_font)
        )
        assert elided != long_name and elided.endswith("…")
        assert StatusDelegate.radio_rect(cell).right() < name_rect.left() <= name_rect.right() < tag.left()
        assert cell.contains(name_rect) and cell.contains(tag)
    window.set_theme("light")
    window.close()
    window._directory_changed(str(manifest))
    assert not window.debounce.isActive()
    print("Game tree, parent and child selection, import assignment, filtering and refresh: PASS")
    print("Source labels, Lua and Manifest states, historical mix and fixed layout: T469-T478 PASS")


def run_association_library(root):
    window = MainWindow(root / "association-data", steam=FakeSteam(), catalog=False)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "association startup")
    window.audit.setInterval(60_000)
    fixtures = {name: make_archive(root / f"{name}.zip", {f"{name}.lua": name.encode()})
                for name in ("BeaverOne", "BeaverTwo", "Source", "MoveOnly", "Unrelated")}
    ids = {}
    reports, empty_games = [], []

    def seed(manager):
        for name, path in fixtures.items():
            ids[name] = manager.import_resource(path).game_id
        # Model an existing library with duplicate titles created by v0.3.0.
        with manager.db:
            manager.db.execute("UPDATE game SET name = 'Beaver' WHERE id = ?", (ids["BeaverOne"],))
            manager.db.execute("UPDATE game SET name = 'bEAVER' WHERE id = ?", (ids["BeaverTwo"],))
        return "Seeded", []

    def idle(name):
        wait_until(lambda: window.future is None, name)

    def game(key):
        return next(game for game in window.snapshot["games"] if game["id"] == key)

    def row(key):
        return next(window.proxy.index(i, 0) for i in range(window.proxy.rowCount())
                    if window.proxy.index(i, 0).data(ENTRY)["id"] == key)

    def action(index, title):
        menu = window.row_actions(index)
        menu_commands(menu)[title].trigger()
        menu.deleteLater()

    def reject_merge(dialog):
        assert dialog.windowTitle() == "发现同名游戏"
        assert dialog.target.count() == 2 and not dialog.confirm.isEnabled()
        return dialog.DialogCode.Rejected

    def accept_merge(dialog):
        dialog.target.setCurrentIndex(dialog.target.findData(ids["BeaverTwo"]))
        assert dialog.confirm.isEnabled()
        assert "2 个资源包" in dialog.preview.toPlainText()
        return dialog.DialogCode.Accepted

    def move_to(target):
        def accept(dialog):
            field = dialog.field
            assert "当前所属" in dialog.findChild(QTextEdit).toPlainText()
            field.mode.setCurrentIndex(1)
            field.existing.setCurrentIndex(field.existing.findData(target))
            assert dialog.confirm.isEnabled()
            return dialog.DialogCode.Accepted
        return accept

    window.submit("Seed fixtures", seed)
    idle("seed duplicate titles")
    with (patch("resourcemgr.ui.text_input", return_value=("  BEAVER ", True)),
          patch("resourcemgr.ui.MergeDialog.exec", new=reject_merge)):
        action(row(ids["Source"]), "编辑游戏名称")
    assert game(ids["Source"])["name"] == "Source" and len(window.snapshot["games"]) == 5

    with (patch("resourcemgr.ui.text_input", return_value=("  BEAVER ", True)),
          patch("resourcemgr.ui.MergeDialog.exec", new=accept_merge)):
        action(row(ids["Source"]), "编辑游戏名称")
    idle("confirm exact-name merge")
    assert {p["name"] for p in game(ids["BeaverTwo"])["packages"]} == {"Source", "BeaverTwo"}
    assert len(game(ids["BeaverOne"])["packages"]) == 1
    assert ids["Source"] not in {g["id"] for g in window.snapshot["games"]}

    with patch.object(window, "offer_delete_empty_games", side_effect=empty_games.extend):
        with patch("resourcemgr.ui.MoveDialog.exec", new=move_to(ids["BeaverTwo"])):
            select_row(window, row(ids["MoveOnly"]))
            action(row(ids["MoveOnly"]), "移动资源包…")
            idle("move from single package game menu")
        assert {g["id"] for g in empty_games} == {ids["MoveOnly"]}
        assert [p["name"] for p in window.selected()] == ["MoveOnly"]
        parent = row(ids["BeaverTwo"])
        window.table.expand(parent)
        child = next(window.proxy.index(i, 0, parent) for i in range(window.proxy.rowCount(parent))
                     if window.proxy.index(i, 0, parent).data(ENTRY)["name"] == "Source")
        with patch("resourcemgr.ui.MoveDialog.exec", new=move_to(ids["Unrelated"])):
            action(child, "移动资源包…")
            idle("move child alone")
        assert {p["name"] for p in game(ids["Unrelated"])["packages"]} == {"Source", "Unrelated"}
        select_row(window, row(ids["BeaverTwo"]))
        with patch("resourcemgr.ui.MoveDialog.exec", new=move_to(ids["Unrelated"])):
            action(row(ids["BeaverTwo"]), "移动所选资源包（2）…")
            idle("batch move from parent selection")
        assert len(game(ids["Unrelated"])["packages"]) == 4
        assert not game(ids["BeaverTwo"])["packages"]

    select_row(window, row(ids["Unrelated"]))
    select_row(window, row(ids["BeaverOne"]), add=True)

    def merge_selected(dialog):
        dialog.target.setCurrentIndex(dialog.target.findData(ids["Unrelated"]))
        dialog.name.setText("Combined")
        assert "5 个资源包" in dialog.preview.toPlainText() and dialog.confirm.isEnabled()
        return dialog.DialogCode.Accepted

    with patch("resourcemgr.ui.MergeDialog.exec", new=merge_selected):
        action(row(ids["Unrelated"]), "合并游戏…")
    idle("explicit multi-game merge")
    assert game(ids["Unrelated"])["name"] == "Combined" and len(window.selected()) == 5
    assert window.proxy.rowCount(row(ids["Unrelated"])) == 5

    blank_zip = make_archive(root / "Blank.zip", {"blank.lua": b"blank"})
    other_zip = make_archive(root / "Independent.zip", {"another.lua": b"separate"})

    def assign_blanks(dialog):
        field = dialog.fields[0][1]
        field.name.setText("  combined ")
        assert not dialog.confirm.isEnabled() and "同名" in dialog.warning.text()
        field.name.setText("Blank")
        assert dialog.confirm.isEnabled() and not dialog.shared.isChecked()
        return dialog.DialogCode.Accepted

    with patch.object(window, "show_import_result", side_effect=reports.append):
        with patch("resourcemgr.ui.AssignmentDialog.exec", new=assign_blanks):
            simulate_qt_drop(window, [blank_zip, other_zip], QPoint(34, window.table.viewport().height() - 5))
            idle("blank drop with another game selected")
        assert reports[-1].assignments == (("Blank.zip", "Blank"), ("Independent.zip", "Independent"))
        assert len(game(ids["Unrelated"])["packages"]) == 5

        external = make_archive(root / "Outside.zip", {"outside.lua": b"outside"})
        window.search.setText("Combined")
        point = window.table.visualRect(row(ids["Unrelated"])).center()
        with patch("resourcemgr.ui.AssignmentDialog.exec", side_effect=AssertionError("stale drop must be rejected")):
            simulate_qt_drop(window, [external], point, before_release=lambda: window.search.setText("Blank"),
                             accepted=False)
        assert window.future is None and "拖放目标已变化" in window.status_message.text()
        assert len(reports) == 1

        started, proceed = Event(), Event()
        import_resource = Manager.import_resource

        def held_import(manager, *args, **kwargs):
            started.set()
            assert proceed.wait(6), "Isolated import did not resume"
            return import_resource(manager, *args, **kwargs)

        with patch.object(Manager, "import_resource", new=held_import):
            window.search.setText("Combined")
            point = window.table.visualRect(row(ids["Unrelated"])).center()
            simulate_qt_drop(window, [external], point)
            try:
                wait_until(started.is_set, "capture async target")
                window.search.setText("Independent")
            finally:
                proceed.set()
            idle("import retains captured target")
        assert reports[-1].assignments == (("Outside.zip", "Combined"),)
        assert len(game(ids["Unrelated"])["packages"]) == 6
    window.close()
    print("Same-name prompt/cancellation, explicit merge, single/batch moves and stale drag target: PASS")


def run_websites(root):
    data = root / "website-data"
    window = MainWindow(data, steam=FakeSteam(), catalog=False)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "website startup")
    page = window.website_page
    settings = window.nav.button(SETTINGS_PAGE)
    version = window.findChild(QLabel, "version")
    distances = []
    for size in ((850, 530), (1080, 680), (1260, 780)):
        window.resize(*size)
        for index, title in enumerate(PAGES):
            window.nav.button(index).click()
            assert window.title.text() == title and window.pages.currentIndex() == index
            assert window.nav.checkedId() == index
        QApplication.processEvents()
        assert settings.geometry().bottom() < version.y()
        distances.append(settings.y() - window.nav.button(WEBSITE_PAGE).geometry().bottom())
    assert sorted(set(distances)) == distances and min(distances) > 0

    window.nav.button(WEBSITE_PAGE).click()
    assert page.proxy.rowCount() == 0
    assert not page.open_button.isEnabled() and not page.copy_button.isEnabled()
    address = "example.com:8443/path?q=one%20two&sort=1#fragment"
    complete = "https://" + address
    resets = []
    page.model.modelReset.connect(lambda: resets.append(True))

    def enter_first(dialog):
        dialog.name.setText("  收藏 Alpha  ")
        dialog.url.setText(f" {address} ")
        dialog.description.setPlainText("说明关键字 Beta\n第二行")
        assert dialog.preview.text() == complete and not dialog.preview.isHidden()
        dialog.accept()
        return dialog.result()

    with patch("resourcemgr.website_page.WebsiteDialog.exec", new=enter_first):
        page.add_button.click()
    wait_until(lambda: page.model.rowCount() == 1 and window.future is None, "website created")
    first = page.selected()
    assert first.name == "收藏 Alpha" and first.url == complete

    dialog = WebsiteDialog(page, page.model.rows)
    dialog.accept()
    assert dialog.values is None and "网站名称" in dialog.error.text()
    dialog.name.setText("Duplicate")
    dialog.url.setText(complete)
    dialog.accept()
    assert dialog.values is None and "已收藏" in dialog.error.text()
    dialog.url.setText("javascript:alert(1)")
    dialog.accept()
    assert dialog.values is None and "HTTP" in dialog.error.text()
    dialog.deleteLater()

    for search in ("aLpHa", "EXAMPLE.COM", "bEtA", "第二行"):
        page.search.setText(search)
        assert page.proxy.rowCount() == 1
    page.search.setText("no match")
    assert page.proxy.rowCount() == 0 and not page.open_button.isEnabled() and not page.copy_button.isEnabled()
    page.search.setText("ALPHA")
    page.table.selectRow(0)
    window.nav.button(0).click()
    window.nav.button(WEBSITE_PAGE).click()
    assert page.search.text() == "ALPHA" and page.selected() == first

    with patch("resourcemgr.website_page.QDesktopServices.openUrl", return_value=True) as launch:
        page.open_button.click()
        website_url = launch.call_args.args[0]
        assert bytes(website_url.toEncoded()).decode("ascii") == complete
        assert "已请求" in window.status_message.text()
        cell = page.table.visualRect(page.proxy.index(0, 3))
        target = page.table.actions.button_rect(cell, 0).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=target)
        assert launch.call_count == 2
        body = page.table.visualRect(page.proxy.index(0, 0)).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=body)
        QTest.mouseDClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=body)
        assert launch.call_count == 3
        page.copy_button.click()
        target = page.table.actions.button_rect(cell, 1).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=target)
        assert launch.call_count == 3
        assert QApplication.clipboard().text() == complete
        assert window.status_message.text() == "已复制网站链接"
    with patch("resourcemgr.website_page.QDesktopServices.openUrl", return_value=False):
        page.open_button.click()
        assert "无法打开" in window.status_message.text()

    with patch.object(page, "menu") as more:
        target = page.table.actions.button_rect(page.table.visualRect(page.proxy.index(0, 3)), 2).center()
        QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=target)
        assert more.call_args.args[0] == first

    updated_url = "https://example.org/" + "long-segment/" * 25 + "?a=1&b=2#target"

    def edit_saved(dialog):
        assert dialog.name.text() == first.name and dialog.url.text() == first.url
        dialog.name.setText("Alpha 已编辑")
        dialog.url.setText(updated_url)
        dialog.description.setPlainText("新的说明")
        dialog.accept()
        return dialog.result()

    with patch("resourcemgr.website_page.WebsiteDialog.exec", new=edit_saved):
        page.edit(first)
    wait_until(lambda: window.future is None and page.selected().url == updated_url, "website edited")
    updated = page.selected()
    assert updated.id == first.id and updated.description == "新的说明"
    assert page.search.text() == "ALPHA" and not resets
    assert "a=1&amp;b=2#target" in page.proxy.index(0, 1).data(Qt.ItemDataRole.ToolTipRole)
    with patch("resourcemgr.website_page.WebsiteDialog.exec", return_value=WebsiteDialog.DialogCode.Rejected):
        page.edit(updated)
        assert window.future is None and page.selected() == updated

    light_style = QApplication.instance().styleSheet()
    window.nav.button(SETTINGS_PAGE).click()
    window.appearance.setCurrentIndex(window.appearance.findData("dark"))
    wait_until(lambda: window.future is None and window.theme == "dark", "persist dark theme")
    window.nav.button(WEBSITE_PAGE).click()
    assert QApplication.instance().styleSheet() != light_style and page.selected() == updated
    assert page.table.rowHeight(0) == 41 and page.table.columnWidth(3) == 120
    with patch.object(page, "confirm_delete", return_value=False) as confirmation:
        page.delete(updated)
        confirmation.assert_called_once_with(updated)
        assert page.selected() == updated
    window.close()

    reopened = MainWindow(data, steam=FakeSteam(), catalog=False)
    reopened.show()
    wait_until(lambda: reopened.ready and reopened.future is None, "website reopen")
    reopened.nav.button(WEBSITE_PAGE).click()
    page = reopened.website_page
    assert reopened.theme == "dark" and page.proxy.index(0, 0).data(SITE) == updated
    with patch.object(page, "confirm_delete", return_value=True):
        page.delete(updated)
    wait_until(lambda: reopened.future is None and page.model.rowCount() == 0, "website deleted")
    assert not page.open_button.isEnabled() and not page.copy_button.isEnabled()
    reopened.close()
    print("Website navigation, create/edit/delete/search, opening, clipboard, restart and themes: PASS")


def run_core_switch(root):
    steam = FakeSteam(running=True)
    window = MainWindow(root / "core-switch-data", steam=steam, catalog=False)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "core switch startup")
    window.show_page(1)
    deployed = root / "core-switch-target"
    binary = deployed / "core.bin"
    package = make_archive(root / "core-switch.zip", {"core.bin": b"isolated component"})

    def seed(manager):
        manager.save_settings({"A": "", "B": "", "C": str(deployed)})
        manager.import_core(package)
        return "准备完成", []

    window.submit("正在准备测试核心包…", seed)
    wait_until(lambda: window.future is None, "core switch import")
    assert window.core_install.text() == "开启" and window.core_uninstall.text() == "关闭"
    assert window.core_install.isEnabled() and not window.core_uninstall.isEnabled()
    assert window.core_replace.isEnabled()
    window.core_install.click()
    wait_until(lambda: window.future is None, "core enable with Steam running")
    assert binary.is_file() and "已开启" in window.core_status.text()
    assert steam.events == [] and "运行中" in window.steam_status.text()
    assert window.core_uninstall.isEnabled() and not window.core_replace.isEnabled()
    with patch.object(window, "confirm_steam_shutdown", return_value=False) as confirm:
        window.core_uninstall.click()
        wait_until(lambda: not window.core_closing, "cancel Steam shutdown")
        confirm.assert_called_once()
    assert binary.is_file() and steam.events == []

    entered, proceed = Event(), Event()
    steam.on_exit = lambda: (entered.set(), proceed.wait(5))
    problems = []
    steam.start_error = "模拟 Steam 启动失败"
    stages = []
    window.core_progress.connect(lambda text, _: stages.append(text))
    with (patch.object(window, "confirm_steam_shutdown", return_value=True) as confirm,
          patch.object(window, "show_problems", side_effect=lambda rows, **_: problems.extend(rows))):
        try:
            window.core_uninstall.click()
            wait_until(lambda: entered.is_set() and "正在退出" in window.steam_status.text(), "exit in flight")
            assert not any(button.isEnabled() for button in
                           (window.core_install, window.core_uninstall, window.core_replace))
            window.uninstall_core()
            window.uninstall_core()
        finally:
            proceed.set()
        wait_until(lambda: not window.core_closing and bool(problems), "finish with Steam startup failure")
        confirm.assert_called_once()
    assert steam.events == ["exit", "release", "start"]
    assert not binary.exists() and "已关闭" in window.core_status.text()
    assert "未运行" in window.steam_status.text() and "模拟 Steam 启动失败" in problems[0]
    assert "正在核验组件状态……" in stages and "正在重新启动 Steam……" in stages
    assert window.core_install.isEnabled() and window.core_replace.isEnabled()
    window.close()
    print("Core enable/disable, Steam confirmation, in-flight controls and startup failure: PASS")


def run_steam_metadata(root):
    class WaitingStore(Catalog):
        def search(self, query, **options):
            if query == "Age of Wonders 4":
                entered.set()
                assert proceed.wait(6)
            return super().search(query, **options)

        def with_cover(self, game):
            from dataclasses import replace
            reference = f"{game.appid}-1234567812345678.jpg"
            if not (window.covers.directory / reference).exists():
                window.covers.directory.mkdir(exist_ok=True)
                image = QImage(240, 112, QImage.Format.Format_RGB32)
                image.fill(0xff4878a7)
                assert image.save(str(window.covers.directory / reference))
            return replace(game, cover_ref=reference)

    entered, proceed = Event(), Event()
    window = MainWindow(root / "steam-metadata-qt", steam=FakeSteam(), catalog=WaitingStore())
    window.show()
    wait_until(lambda: window.ready and window.future is None, "Steam metadata UI startup")
    paths = [make_archive(root / filename, {file: filename.encode()}) for filename, file in (
        ("Age_of_Wonders_4_T9.zip", "first.lua"),
        ("ManifestHub3-1669000.zip", "second.manifest"),
        ("Cyberpunk_2077_T9.zip", "cyber.lua"),
        ("Offline_Unknown.zip", "unknown.lua"),
    )]
    lua = root / "steam-qt-lua"
    manifest = root / "steam-qt-manifest"
    def configure(manager):
        manager.save_settings({"A": str(lua), "B": str(manifest), "C": ""})
        return "已配置测试目录", []

    window.submit("配置测试目录", configure)
    wait_until(lambda: window.future is None, "isolated metadata configuration")
    try:
        simulate_qt_drop(window, paths)
        wait_until(lambda: entered.is_set() and len(window.snapshot["resources"]) == 4, "stage all ZIPs before network")
        window.refresh()
        wait_until(lambda: window.future is None, "local status refresh during network")
    finally:
        proceed.set()
    wait_until(lambda: 0 in window.page_details and window.future is None, "smart import receipt")
    assert not window.findChildren(SteamReceipt)
    window.status_details.click()
    assert window.findChildren(SteamReceipt)
    window.findChildren(SteamReceipt)[0].close()
    assert len(window.snapshot["games"]) == 3

    def row(appid):
        return next(index for at in range(window.proxy.rowCount())
                    if (index := window.proxy.index(at, 0)).data(ENTRY).get("appid") == appid)

    game = row(WONDERS.appid)
    assert game.data() == WONDERS.zh_name
    assert game.siblingAtColumn(APPID).data() == str(WONDERS.appid)
    assert game.siblingAtColumn(PACKAGES).data() == "2"
    assert window.table.visualRect(game).height() == 70
    assert Path(window.covers.path(game.data(ENTRY)["cover_ref"])).is_file()
    window.table.viewport().grab()
    assert not window.table.itemDelegate().pixmaps[game.data(ENTRY)["cover_ref"]].isNull()
    window.table.expand(game)
    child = window.proxy.index(0, 0, game)
    assert child.data().endswith(".zip") and child.data(SOURCE_LABEL) == "备用"
    assert child.siblingAtColumn(APPID).data() == ""
    assert all(child.siblingAtColumn(col).data() in ("不包含", "未安装") for col in (LUA, MANIFEST))
    assert window.table.visualRect(child).height() == 41
    for query, appid in ((WONDERS.en_name, WONDERS.appid), (str(CYBER.appid), CYBER.appid),
                         ("ManifestHub3", WONDERS.appid), (WONDERS.zh_name, WONDERS.appid)):
        window.search.setText(query)
        assert window.proxy.rowCount() == 1 and row(appid).isValid()
    window.search.clear()
    game = row(WONDERS.appid)
    choice = next(item for item in game.data(ENTRY)["packages"] if item["original_name"] == paths[0].name)
    window.choose_source(game.data(ENTRY)["id"], choice["id"])
    wait_until(lambda: window.future is None, "choose one active game source")
    select_row(window, row(WONDERS.appid))
    select_row(window, row(CYBER.appid), add=True)
    window.install_selected.click()
    wait_until(lambda: window.future is None, "quick install two games")
    assert (lua / "first.lua").is_file() and (lua / "cyber.lua").is_file()
    assert not (manifest / "second.manifest").exists()
    window.uninstall_selected.click()
    wait_until(lambda: window.future is None, "quick uninstall two games")
    assert not (lua / "first.lua").exists() and not (lua / "cyber.lua").exists()

    window.table.expand(row(WONDERS.appid))
    select_row(window, row(WONDERS.appid))
    window.table.scrollTo(row(WONDERS.appid))
    before_scroll = window.table.verticalScrollBar().value()
    resets = []
    window.model.modelReset.connect(lambda: resets.append(True))
    window.refresh_steam(row(WONDERS.appid).data(ENTRY))
    wait_until(lambda: not window.steam_refreshes and window.future is None, "metadata refresh settings")
    assert window.table.isExpanded(row(WONDERS.appid))
    assert window.table.selectionModel().isSelected(row(WONDERS.appid))
    assert window.table.verticalScrollBar().value() == before_scroll and not resets
    search = SteamSearchDialog(window, window.metadata, str(ELDEN.appid))
    search.show()
    search.search()
    wait_until(lambda: search.list.count() == 1, "manually search by Steam AppID")
    search.list.setCurrentRow(0)
    assert search.confirm_button.isEnabled()
    search.confirm()
    assert search.result_game.appid == ELDEN.appid
    cyber_id = row(CYBER.appid).data(ENTRY)["id"]
    def rename(manager):
        manager.rename_game(cyber_id, CYBER.zh_name)
        return "已保留自定义名称", []

    window.submit("保存自定义名称", rename)
    wait_until(lambda: window.future is None, "store a custom alias")
    window.save_steam(row(CYBER.appid).data(ENTRY), search.result_game)
    wait_until(lambda: window.future is None, "manually correct associated AppID")
    assert row(ELDEN.appid).data() == CYBER.zh_name
    assert row(ELDEN.appid).data(ENTRY)["official_name"] == ELDEN.zh_name
    menu = window.row_actions(row(ELDEN.appid))
    game_info = next(item.menu() for item in menu.actions() if item.text() == "游戏信息")
    assert set(menu_commands(game_info)) == {"编辑游戏名称", "修改 Steam 关联…", "刷新游戏信息",
                                             "打开 Steam 商店页面", "复制 AppID", "使用 Steam 官方名称"}
    menu.deleteLater()
    for theme in ("light", "dark"):
        window.set_theme(theme)
        assert_layout(window, pages=(0,))
    window.close()

    reopened = MainWindow(root / "steam-metadata-qt", steam=FakeSteam(), catalog=Catalog())
    reopened.metadata.catalog.offline = True
    reopened.show()
    wait_until(lambda: reopened.ready and reopened.future is None, "reopen Steam metadata UI offline")
    game = next(game for game in reopened.snapshot["games"] if game.get("appid") == WONDERS.appid)
    pixmap = QImage(reopened.covers.path(game["cover_ref"]))
    assert (pixmap.width(), pixmap.height()) == (240, 112)
    reopened.close()
    print("Steam intake with delayed lookup, covers, metadata search, quick actions, view stability and offline reopen: PASS")


def run_game_saves(root):
    class FixtureResolver:
        def running(self, _appid):
            return "未运行"

        def discover(self, appid, rules):
            assert rules and appid == 500
            return Discovery((SavePath(str(local), "directory", "111", "<fixture>", "automatic"),
                              SavePath(str(other), "directory", "222", "<fixture>", "automatic")), ())

    local, other = (root / name for name in ("save-local", "save-other-account"))
    for folder, contents in ((local, b"account-one"), (other, b"account-two")):
        folder.mkdir()
        (folder / "slot.sav").write_bytes(contents)
    data = root / "save-ui-data"
    manifest = SaveManifest(data)
    manifest.install(SAMPLE, '"isolated"')
    window = MainWindow(data, steam=FakeSteam(), catalog=False, save_resolver=FixtureResolver,
                        save_manifest=manifest)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "save UI startup")
    archive = make_archive(root / "saves-ui.zip", {"saves.lua": b"isolated"})
    folder = root / "save-ui-external"

    def seed(manager):
        result = manager.import_resource(archive, game_name="Save UI")
        from resourcemgr.steam_metadata import SteamGame
        manager.link_steam(result.game_id, SteamGame(500, en_name="Save UI"))
        return SaveResponse("Seed", result.game_id)

    window.submit("Seed save GUI", seed)
    wait_until(lambda: window.future is None and len(window.snapshot["games"]) == 1, "save UI fixture")
    game = window.snapshot["games"][0]
    row = window.proxy.index(0, 0)
    assert row.siblingAtColumn(SAVE).data() == "路径未知"
    choose = DiscoveryDialog(window, FixtureResolver().discover(500, manifest.rules(500)))
    assert not choose.commit.isEnabled()
    choose.accounts.setCurrentIndex(2)
    assert choose.commit.isEnabled() and {item.account for item in choose.values()} == {"222"}
    choose.close()
    window.show_page(SETTINGS_PAGE)
    window.save_ui.backup_root.setText(str(folder))
    window.save_ui.set_backup_root()
    wait_until(lambda: window.future is None and window.snapshot.get("save_root") == str(folder),
               "save GUI persists backup folder")
    assert "2 个 AppID" in window.save_ui.manifest_note.text()
    window.show_page(0)
    menu = window.row_actions(row)
    save_items = [item.text() for item in menu.actions() if "存档" in item.text()]
    assert save_items == ["存档管理…"]
    menu_commands(menu)["存档管理…"].trigger()
    menu.deleteLater()
    wait_until(lambda: window.findChildren(SaveDialog) and window.future is None, "save manager opens")
    dialog = next(child for child in window.findChildren(SaveDialog) if child.isVisible())
    assert {"新增路径", "修改路径", "移除路径", "重新识别路径", "打开存档目录", "立即备份",
            "恢复选中备份", "打开备份目录", "解压到独立目录", "删除备份"} <= {
        button.text() for button in dialog.findChildren(QPushButton)
    }
    with patch.object(DiscoveryDialog, "exec", lambda self: (
            self.accounts.setCurrentIndex(1), QDialog.DialogCode.Accepted)[1]):
        dialog.discover()
        wait_until(lambda: dialog.paths.rowCount() == 1 and window.future is None, "save UI scoped discovery")
    assert dialog.paths.item(0, 2).text() == "111"
    assert row.siblingAtColumn(SAVE).data() == "未备份"
    select_row(window, row)
    assert window.backup_selected.isEnabled()
    window.backup_selected.click()
    wait_until(lambda: not window.save_ui.batch_active and window.future is None, "save batch GUI")
    assert row.siblingAtColumn(SAVE).data() == "已备份"
    dialog.refresh()
    wait_until(lambda: dialog.history.rowCount() == 1 and window.future is None, "save history in GUI")
    assert dialog.history.item(0, 3).text() == "1"
    assert str(local) in dialog.note.toolTip()
    assert str(local) in row.siblingAtColumn(SAVE).data(Qt.ItemDataRole.ToolTipRole)
    dialog.show_diagnosis.click()
    details = next(box for box in dialog.findChildren(QDialog) if box.windowTitle() == "存档识别详情")
    assert details.isVisible() and not details.isModal()
    details.close()
    for theme in ("light", "dark"):
        window.set_theme(theme)
        assert_layout(window, pages=(0, SETTINGS_PAGE))
        window.show_page(0)
        assert window.backup_selected.isVisible() and dialog.history.isVisible()
    dialog.close()
    window.close()
    print("Save UI: AppID lookup, account pick, backup directory, batch button, history and themes PASS")


def run_one_click_saves(root):
    from resourcemgr.dialogs import AppDialog, MessageDialog, confirm
    from resourcemgr.steam_metadata import SteamGame

    documents = root / "fixture-local-low"
    saves = documents / "Monomi Park" / "Slime Rancher"
    saves.mkdir(parents=True)
    names = ("save_001.sav", "save_002.sav", "slimerancher.prf", "unrelated.log")
    history = root / "one-click-external"
    for name in names:
        (saves / name).write_bytes(name.encode())

    class FixtureResolver(WindowsSavePaths):
        def __init__(self):
            super().__init__(folders={"winlocallow": documents}, steam_roots=[])

        def running(self, _appid):
            return "未运行"

    data = root / "one-click-data"
    manifest = SaveManifest(data)
    manifest.install(b"""Slime Rancher:
  steam:
    id: 433340
  files:
    '<home>/AppData/LocalLow/Monomi Park/Slime Rancher/*.sav':
      when: [{os: windows, store: steam}]
    '<home>/AppData/LocalLow/Monomi Park/Slime Rancher/slimerancher.prf':
      tags: [save]
""", '"test"')
    window = MainWindow(data, steam=FakeSteam(), catalog=False, save_resolver=FixtureResolver,
                        save_manifest=manifest)
    window.show()
    wait_until(lambda: window.ready and window.future is None, "one-click startup")
    original = make_archive(root / "one-click.zip", {"sample.lua": b"isolated"})
    original_hash = sha256(original.read_bytes()).hexdigest()

    def seed(manager):
        imported = manager.import_resource(original, game_name="Slime Rancher")
        manager.link_steam(imported.game_id, SteamGame(433340, en_name="Slime Rancher"))
        manager.import_resource(make_archive(root / "needs-path.zip", {"second.lua": b"isolated"}),
                                game_name="Needs a path")
        manager.saves.set_root(str(history))
        return SaveResponse("Seeded")

    window.submit("Seed", seed)
    wait_until(lambda: window.future is None and len(window.snapshot["games"]) == 2, "seed games")
    slime = next(game for game in window.snapshot["games"] if game.get("appid") == 433340)
    row = next(window.proxy.index(index, 0) for index in range(window.proxy.rowCount())
               if window.proxy.index(index, 0).data(ENTRY)["id"] == slime["id"])
    select_row(window, row)
    with patch.object(DiscoveryDialog, "exec", side_effect=AssertionError("unambiguous saves must not prompt")):
        window.backup_selected.click()
        wait_until(lambda: not window.save_ui.batch_active and window.future is None, "first one-click backup")
        [first] = (history / "433340").glob("*.zip")
        first_hash = sha256(first.read_bytes()).hexdigest()
        assert {entry["relative"] for entry in validate_bundle(first)["files"]} == set(names[:3])
        assert not any(dialog.isVisible() for dialog in window.findChildren(AppDialog))

        (saves / "save_003.sav").write_bytes(b"new progress")
        with patch.object(manifest, "refresh", side_effect=AssertionError("cached rules work offline")):
            window.backup_selected.click()
            wait_until(lambda: not window.save_ui.batch_active and window.future is None, "offline repeat")
        second, = set((history / "433340").glob("*.zip")) - {first}
        assert {entry["relative"] for entry in validate_bundle(second)["files"]} == {
            *names[:3], "save_003.sav",
        }
        window.table.selectAll()
        window.backup_selected.click()
        wait_until(lambda: not window.save_ui.batch_active and window.future is None, "mixed backup batch")
        assert "备份完成 1" in window.page_messages[0] and "待处理 1" in window.page_messages[0]

    with closing(sqlite3.connect(data / "manager.sqlite3")) as database:
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert database.execute("SELECT pattern FROM save_path WHERE game_id=? ORDER BY pattern",
                                (slime["id"],)).fetchall() == [("",), ("*.sav",)]
        assert database.execute("SELECT source FROM save_path WHERE game_id=? AND pattern='*.sav'",
                                (slime["id"],)).fetchone() == ("automatic-file",)
        assert database.execute("SELECT count(*) FROM save_backup").fetchone() == (3,)
    assert sha256(original.read_bytes()).hexdigest() == original_hash
    [archive] = list((data / "archives").rglob("one-click.zip"))
    assert sha256(archive.read_bytes()).hexdigest() == original_hash
    assert sha256(first.read_bytes()).hexdigest() == first_hash
    assert all((saves / name).read_bytes() == name.encode() for name in names)

    for theme in ("light", "dark"):
        window.set_theme(theme)
        with patch.object(MessageDialog, "exec", return_value=QDialog.DialogCode.Rejected) as execute:
            assert not confirm(window, "删除历史备份", "确认删除选择的备份？", "删除备份")
            execute.assert_called_once()
        window.status_details.click()
        wait_until(lambda: any(box.isVisible() for box in window.findChildren(MessageDialog)), "shared details")
        box = next(box for box in window.findChildren(MessageDialog) if box.isVisible())
        assert box.objectName() == "appDialog" and not box.isModal()
        assert box.layout().contentsMargins().left() > 0
        assert {button.text() for button in box.findChildren(QPushButton)} == {"关闭", "管理待处理游戏"}
        assert box.width() <= 670
        box.close()
    window.close()
    print("T906–T914: one-click backup, offline wildcard rescan, history hashes, mixed batch and dialog actions PASS")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--layout-only", action="store_true", help="Run checks without writing screenshots.")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    app = create_application()
    build = Path.cwd() / "build"
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="stage002-", dir=build, ignore_cleanup_errors=True) as temporary:
        run(Path(temporary), args.output, args.layout_only)
        run_game_library(Path(temporary))
        run_association_library(Path(temporary))
        run_websites(Path(temporary))
        run_core_switch(Path(temporary))
        run_steam_metadata(Path(temporary))
        run_game_saves(Path(temporary))
        run_one_click_saves(Path(temporary))
