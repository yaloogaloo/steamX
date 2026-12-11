"""Qt views and controllers for save management and storage settings."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import Event

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from .data_location import relocate
from .dialogs import AppDialog, MessageDialog, acknowledge, confirm, plain_label as caption, show_details
from .filesystem import ManagerError
from .save_backup import SaveConflict, backup_batch, path_status, source_files
from .save_manifest import SaveManifest
from .save_engine import LudusaviProvider
from .save_paths import (
    DISCOVERY_LABELS, Discovery, SavePath, WindowsSavePaths, discovery_state, review_discovery,
)
from .steam_metadata_page import MetadataJobs
from .steam_process import UNKNOWN


def action(text, callback):
    return QPushButton(text, clicked=callback)


def verify_save_backups(data, appids):
    """Exercise offline discovery and save ZIP publication in the packaged acceptance run."""
    from .data_location import choose_location
    from .service import Manager

    try:
        location = choose_location(data)
        manifest = SaveManifest(location.path)
        manager = Manager(location.path)
        try:
            resolver = WindowsSavePaths()
            engine = LudusaviProvider(manifest, system=resolver)
            candidates = {}
            for appid in dict.fromkeys(appids):
                row = manager.db.execute("SELECT game_id FROM game_steam WHERE appid=?", (appid,)).fetchone()
                if row and manager.saves.needs_discovery(row[0]):
                    candidates[appid] = row[0]
            discoveries = engine.discover_many(candidates) if candidates else {}
            success = True
            for appid in dict.fromkeys(appids):
                row = manager.db.execute("SELECT game_id FROM game_steam WHERE appid=?", (appid,)).fetchone()
                if not row:
                    success = False
                    continue
                game_id = row[0]
                discovery = discoveries.get(appid)
                if discovery is not None:
                    paths = discovery.paths if discovery.state == "found" and discovery.files else ()
                    manager.saves.apply_discovery(game_id, appid, discovery, paths)
                    if not paths:
                        success = False
                        continue
                try:
                    result = manager.saves.backup(game_id, resolver.running, discovery=discovery,
                                                  rescan=lambda: engine.discover_many((appid,))[appid])
                    success = success and result.status == "done"
                except (ManagerError, OSError) as exc:
                    manager.saves.remember_probe(game_id, str(exc), "failed")
                    success = False
            return 0 if success else 1
        finally:
            manager.close()
    except (ManagerError, OSError, sqlite3.Error):
        return 2


@dataclass(frozen=True)
class SaveResponse:
    message: str
    value: object = None


class PathEdit(AppDialog):
    def __init__(self, parent, current=None):
        super().__init__(parent)
        self.setWindowTitle("修改存档路径" if current else "新增存档路径")
        self.resize(560, 225)
        form = self.form()
        self.kind = QComboBox()
        self.kind.addItem("目录", "directory")
        self.kind.addItem("具体文件", "file")
        self.kind.setCurrentIndex(1 if current and current.kind == "file" else 0)
        self.path = QLineEdit(current.path if current else "", placeholderText="输入或浏览绝对路径")
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        row.addWidget(action("浏览…", self.browse))
        form.addRow("类型", self.kind)
        form.addRow("存档路径", row)
        self.account_hint = current.account if current else ""
        self.pattern = QLineEdit(current.pattern if current else "", placeholderText="例如 *.sav，留空匹配目录")
        form.addRow("匹配规则（可选）", self.pattern)
        self.kind.currentIndexChanged.connect(lambda: self.pattern.setEnabled(self.kind.currentData() == "directory"))
        self.pattern.setEnabled(self.kind.currentData() == "directory")
        controls, save = self.actions("保存路径")
        save.setEnabled(bool(self.path.text().strip()))
        self.path.textChanged.connect(lambda text: save.setEnabled(bool(text.strip())))
        self.footer(controls)

    def browse(self):
        if self.kind.currentData() == "file":
            filename, _ = QFileDialog.getOpenFileName(self, "选择具体存档文件", self.path.text())
        else:
            filename = QFileDialog.getExistingDirectory(self, "选择存档目录", self.path.text())
        if filename:
            self.path.setText(filename)

    def value(self):
        pattern = self.pattern.text().strip().replace("\\", "/") if self.pattern.isEnabled() else ""
        return SavePath(self.path.text().strip(), self.kind.currentData(), self.account_hint, pattern=pattern)


class DiscoveryDialog(AppDialog):
    def __init__(self, parent, discovery, *, backup=False):
        super().__init__(parent, tone="warning")
        self.setWindowTitle("选择存档位置")
        self.resize(560, 285)
        layout = self.body
        reasons = review_discovery(discovery)
        note = "\n".join((*reasons, *discovery.notes))
        self.require_choice = bool(discovery.review or any("位置" in reason for reason in reasons))
        self.rows = discovery.paths
        self.list = QListWidget()
        layout.addWidget(self.list)
        if note:
            reason = caption(note.splitlines()[0])
            reason.setToolTip(note)
            reason.setWordWrap(True)
            layout.addWidget(reason)
        buttons, self.commit = self.actions("使用所选路径并备份" if backup else "保存所选路径")
        self.footer(buttons)
        self.list.itemChanged.connect(self.update_commit)
        self.populate()

    def populate(self):
        self.list.clear()
        for path in self.rows:
            item = QListWidgetItem(f"{path.path}  ·  {path.pattern}" if path.pattern else path.path)
            item.setToolTip("\n".join(filter(None, (path.path, path.template))))
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked if self.require_choice else Qt.CheckState.Checked)
            self.list.addItem(item)
        self.update_commit()

    def update_commit(self):
        chosen = self.values()
        alternatives = [(path.template, path.account) for path in chosen if path.template]
        valid = bool(chosen) and len(set(alternatives)) == len(alternatives)
        self.commit.setEnabled(valid)

    def values(self):
        return [row.data(Qt.ItemDataRole.UserRole) for index in range(self.list.count())
                if (row := self.list.item(index)).checkState() == Qt.CheckState.Checked]


class SaveDialog(AppDialog):
    def __init__(self, controller, game):
        super().__init__(controller.window)
        self.controller, self.game = controller, game
        self.path_rows, self.history_rows = [], []
        self.closed = False
        self.finished.connect(lambda _: setattr(self, "closed", True))
        self.setWindowTitle("游戏存档管理")
        self.resize(780, 565)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = self.body
        heading = QHBoxLayout()
        cover = controller.window.covers.path(game.get("cover_ref", ""))
        if cover:
            pixmap = QPixmap(str(cover))
            if not pixmap.isNull():
                image = QLabel()
                image.setPixmap(pixmap.scaled(QSize(120, 56), Qt.AspectRatioMode.KeepAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation))
                heading.addWidget(image)
        identity = QVBoxLayout()
        identity.addWidget(caption(game.get("display_name", game["name"]), "sectionTitle"))
        identity.addWidget(caption(f"AppID {game['appid']}" if game.get("appid") else "未关联 Steam", "muted"))
        heading.addLayout(identity, 1)
        layout.addLayout(heading)
        self.note = caption("", "muted")
        self.diagnosis = ""
        diagnostic = QHBoxLayout()
        diagnostic.addWidget(self.note, 1)
        self.show_diagnosis = action("查看识别详情", self.diagnosis_details)
        self.show_diagnosis.hide()
        diagnostic.addWidget(self.show_diagnosis)
        layout.addLayout(diagnostic)
        self.paths = self.grid(("存档根目录", "来源", "账号", "匹配规则", "文件数", "状态"))
        layout.addWidget(self.paths, 1)
        paths_toolbar = QHBoxLayout()
        for label, callback in (("新增路径", lambda: self.edit(None)), ("修改路径", self.edit_current),
                                ("移除路径", self.remove), ("重新识别路径", self.discover),
                                ("打开存档目录", self.open_save)):
            paths_toolbar.addWidget(action(label, callback))
        paths_toolbar.addStretch()
        layout.addLayout(paths_toolbar)
        self.history = self.grid(("备份 ZIP", "批次", "原目录", "时间", "大小", "文件数", "状态"))
        self.history.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.history.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history.customContextMenuRequested.connect(self.history_cloud_menu)
        layout.addWidget(caption("历史备份", "sectionTitle"))
        layout.addWidget(caption("恢复前退出游戏，并留意 Steam Cloud 同步冲突。", "muted"))
        layout.addWidget(self.history, 1)
        buttons = QHBoxLayout()
        for label, callback in (("立即备份", lambda: controller.start_backup([game], self.refresh)),
                                ("恢复选中备份", self.restore), ("打开备份目录", self.open_backup),
                                ("指定目录恢复…", self.restore_to), ("解压到独立目录", self.export_archive),
                                ("删除备份", self.remove_backup)):
            buttons.addWidget(action(label, callback))
        buttons.addStretch()
        layout.addLayout(buttons)
        controls, _ = self.actions(cancel="关闭")
        self.footer(controls)

    @staticmethod
    def grid(labels):
        table = QTableWidget(0, len(labels))
        table.setHorizontalHeaderLabels(labels)
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(True)
        return table

    @staticmethod
    def fill(table, entries):
        table.setRowCount(len(entries))
        for index, row in enumerate(entries):
            for column, value in enumerate(row):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                table.setItem(index, column, cell)

    def refresh(self):
        if self.closed or not self.isVisible():
            return
        game_id = self.game["id"]

        def fetch(manager):
            store = manager.saves
            rows = []
            active = {root.key for root in store.backup_paths(game_id)}
            for path in store.paths(game_id):
                if path.key not in active:
                    rows.append((path, "历史恢复映射", "—"))
                    continue
                try:
                    state = "有效" if path_status(path) == "present" else "路径失效"
                    count = str(len(source_files(path))) if state == "有效" else "—"
                except (ManagerError, OSError):
                    state, count = "无法安全读取", "—"
                rows.append((path, state, count))
            return SaveResponse("存档信息已更新", (rows, store.backups(game_id), store.presentation(game_id)))

        def complete(result, error):
            if not self.closed and self.isVisible() and not error:
                rows, self.history_rows, state = result.value
                self.path_rows = [path for path, _, _ in rows]
                self.note.setText(state[0])
                self.diagnosis = state[1]
                self.note.setToolTip(self.diagnosis)
                self.show_diagnosis.setVisible(bool(self.diagnosis))
                self.fill(self.paths, [(path.path, "手动" if path.source == "manual" else "Ludusavi",
                                       path.account or "本机", path.pattern or (
                                           "单个文件" if path.kind == "file" else "目录"),
                                       count, status) for path, status, count in rows])
                self.fill(self.history, [(Path(record["path"]).name, (record["batch_id"] or "旧版")[:8],
                                          record["origin"] or "历史映射", record["created"],
                                          f"{record['size']:,} B", str(record["file_count"]),
                                          ("可用 · 批次部分成功" if record["batch_status"] in {"partial", "interrupted"}
                                           else "已核验") if record["available"] else "缺失或已变更")
                                         for record in self.history_rows])
                for index, record in enumerate(self.history_rows):
                    state_item = self.history.item(index, 6)
                    cloud_state = self.controller.window.cloud_ui.asset_status("save", record["id"])
                    state_item.setToolTip(f"{state_item.text()}\nGoogle Drive · {cloud_state}（右键操作）")

        self.controller.submit("正在读取存档信息…", fetch, complete)

    def history_cloud_menu(self, position):
        index = self.history.indexAt(position).row()
        if 0 <= index < len(self.history_rows):
            menu = self.controller.window.cloud_ui.asset_menu(self, "save", self.history_rows[index]["id"])
            menu.exec(self.history.viewport().mapToGlobal(position))

    def diagnosis_details(self):
        show_details(self, "存档识别详情", self.note.text(), self.diagnosis.splitlines())

    def selected(self, control, rows):
        index = control.currentRow()
        return rows[index] if 0 <= index < len(rows) else None

    def edit(self, root):
        dialog = PathEdit(self, root)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            value = dialog.value()
            self.controller.submit("正在保存存档路径…", lambda manager: SaveResponse(
                "存档路径已保存", manager.saves.add_path(self.game["id"], value, replace_key=root.key if root else None),
            ), lambda *_: self.refresh())

    def edit_current(self):
        root = self.selected(self.paths, self.path_rows)
        if root:
            self.edit(root)

    def remove(self):
        root = self.selected(self.paths, self.path_rows)
        if root:
            self.controller.submit("正在移除存档路径…", lambda manager: SaveResponse(
                "已移除路径配置", manager.saves.remove_path(self.game["id"], root.key)), lambda *_: self.refresh())

    def discover(self):
        self.controller.discover_for(self.game, self.refresh, parent=self)

    def open_save(self):
        selected = self.selected(self.paths, self.path_rows)
        if selected:
            self.controller.open_directory(Path(selected.path), file=selected.kind == "file")

    def open_backup(self):
        selected = self.selected(self.history, self.history_rows)
        path = selected["path"] if selected else self.controller.window.snapshot.get("save_root", "")
        self.controller.open_directory(Path(path) if path else None, file=bool(selected))

    def restore(self):
        selected = sorted({index.row() for index in self.history.selectionModel().selectedRows()})
        records = [self.history_rows[index] for index in selected]
        if records:
            self.controller.restore(self.game, records, self.refresh, self)

    def restore_to(self):
        selected = self.history.selectionModel().selectedRows()
        if len(selected) != 1:
            self.note.setText("指定目录恢复时请选择一份 ZIP。")
            return
        folder = QFileDialog.getExistingDirectory(self, "选择恢复目标目录")
        if folder:
            record = self.history_rows[selected[0].row()]
            self.controller.restore(self.game, [record], self.refresh, self, target=Path(folder))

    def export_archive(self):
        record = self.selected(self.history, self.history_rows)
        if record:
            self.controller.export_archive(self.game, record, self)

    def remove_backup(self):
        record = self.selected(self.history, self.history_rows)
        if record and confirm(self, "删除历史备份", f"永久删除这份存档备份？\n{record['path']}", "删除备份"):
            self.controller.submit("正在删除指定备份…", lambda manager: SaveResponse(
                "已删除所选备份", manager.saves.delete_backup(self.game["id"], record["id"])),
                lambda *_: self.refresh())


class SaveUi(QObject):
    batch_progress = Signal(int, int, str, str, str)

    def __init__(self, window, config=None, source="command", *, manifest=None, resolver=WindowsSavePaths):
        super().__init__(window)
        self.window = window
        self.config, self.source, self.resolver = config, source, resolver
        self.manifest = manifest or SaveManifest(window.data_directory)
        self.network = MetadataJobs(self, self.manifest, None)
        self.batch_progress.connect(self.show_progress, Qt.ConnectionType.QueuedConnection)
        self.cancel = None
        self.batch_active = False
        self.relocating = False
        self.restarting = False

    def submit(self, status, work, completed=None, *, mode="cached"):
        def result(value, error):
            if error and not isinstance(error, SaveConflict):
                self.window.show_problems([str(error)])
            if completed:
                completed(value, error)
        self.window.submit(status, work, mode=mode, completion=result)

    def settings(self, layout):
        for title in ("存档管理", "软件数据存储"):
            panel = QFrame(objectName="surface")
            contents = QVBoxLayout(panel)
            contents.setContentsMargins(18, 12, 18, 12)
            contents.addWidget(caption(title, "sectionTitle"))
            row = QHBoxLayout()
            if title == "存档管理":
                self.backup_root = QLineEdit(placeholderText="选择独立的存档备份目录")
                row.addWidget(self.backup_root, 1)
                row.addWidget(action("浏览…", self.choose_backup_root))
                row.addWidget(action("保存", self.set_backup_root))
                row.addWidget(action("打开目录", lambda: self.open_directory(
                    Path(self.backup_root.text()) if self.backup_root.text() else None)))
                contents.addLayout(row)
                row = QHBoxLayout()
                self.manifest_note = caption("路径数据库尚未下载", "muted")
                row.addWidget(self.manifest_note, 1)
                self.manifest_button = action("更新存档路径数据库", self.update_manifest)
                row.addWidget(self.manifest_button)
                try:
                    self.manifest_info(self.manifest.info())
                except (ManagerError, OSError):
                    self.manifest_note.setText("路径数据库不可读，请手动更新")
            else:
                self.data_path = QLineEdit(str(self.window.data_directory))
                self.data_path.setReadOnly(True)
                self.data_path.setToolTip("数据库、原始 ZIP、资源缓存及封面的实际位置")
                row.addWidget(self.data_path, 1)
                self.migrate_button = action("迁移数据目录…", self.migrate)
                self.migrate_button.setEnabled(self.config is not None and self.source in ("default", "configured"))
                if not self.migrate_button.isEnabled():
                    self.migrate_button.setToolTip("命令行或环境变量正在指定数据目录。")
                row.addWidget(self.migrate_button)
            contents.addLayout(row)
            layout.addWidget(panel)

    def render(self, snapshot, reload):
        if reload or not self.backup_root.isModified():
            self.backup_root.setText(snapshot.get("save_root", ""))

    def choose_backup_root(self):
        choice = QFileDialog.getExistingDirectory(self.window, "选择独立的备份目录", self.backup_root.text())
        if choice:
            self.backup_root.setText(choice)
            self.backup_root.setModified(True)

    def set_backup_root(self):
        value = self.backup_root.text().strip()

        def complete(_result, error):
            if not error:
                self.backup_root.setModified(False)
                self.backup_root.setText(self.window.snapshot.get("save_root", ""))

        self.submit("正在保存备份目录…", lambda manager: SaveResponse(
            "新备份将使用指定目录", manager.saves.set_root(value)), complete)

    def manifest_info(self, info):
        if info:
            self.manifest_note.setText(f"Ludusavi · {info['appids']:,} 个 AppID · {info['updated'][:16]}")
            self.manifest_note.setToolTip(f"SHA-256 {info['version']}\nETag {info['etag']}")

    def update_manifest(self):
        if self.relocating or self.restarting or not self.window.ready:
            return
        self.manifest_button.setEnabled(False)
        self.manifest_note.setText("正在后台获取存档路径数据库…")

        def received(info, error):
            self.manifest_button.setEnabled(True)
            if error:
                self.manifest_note.setText("路径数据库更新失败")
                self.window.show_problems([str(error)])
                try:
                    self.manifest_info(self.manifest.info())
                except (ManagerError, OSError):
                    pass
            else:
                self.manifest_info(info)

        self.network.submit(lambda manifest: manifest.refresh(), received)

    def open_directory(self, path, *, file=False):
        if path is None:
            self.window.show_problems(["尚未设置目标目录。"])
            return
        folder = path.parent if file else path
        if not folder.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.window.show_problems([f"无法打开目录：{folder}"])

    def management(self, game, *, for_paths=False, restore=False):
        dialog = SaveDialog(self, game)
        dialog.show()
        dialog.refresh()
        if for_paths:
            dialog.edit(None)
        if restore:
            dialog.note.setText("在下方选择一份历史备份，再点击「恢复选中备份」。")

    def discover_games(self, games, manifest, cancel=lambda: False):
        linked = any(game.get("appid") for game in games)
        failure = ""
        if linked:
            try:
                if not manifest.info():
                    manifest.refresh()
            except (ManagerError, OSError) as exc:
                failure = str(exc)
        try:
            resolver = self.resolver()
        except (ManagerError, OSError) as exc:
            failure = str(exc)
            resolver = None
        by_appid = {}
        if linked and not failure and self.resolver is WindowsSavePaths:
            by_appid = LudusaviProvider(manifest, system=resolver).discover_many(
                (game["appid"] for game in games if game.get("appid")), cancel
            )
        results = {}
        for game in games:
            if cancel():
                break
            appid = game.get("appid")
            if not appid:
                result = Discovery((), ("尚未关联 Steam，可手动设置存档路径。",))
            elif failure:
                result = Discovery((), (failure,), state="failed")
            elif appid in by_appid:
                result = by_appid[appid]
            else:
                try:
                    result = resolver.discover(appid, manifest.rules(appid))
                except (ManagerError, OSError) as exc:
                    result = Discovery((), (str(exc),), state="failed")
            results[game["id"]] = result
        return results

    def discover_for(self, game, refreshed=None, *, parent=None):
        if self.relocating or self.restarting:
            return

        def complete(results, error):
            if parent is not None and getattr(parent, "closed", False):
                return
            if error:
                self.window.show_problems([str(error)])
                return
            discovery = results[game["id"]]
            try:
                data = self.manifest.info()
            except (ManagerError, OSError):
                data = {}
            self.manifest_info(data)
            paths = []
            if discovery.paths and not (discovery.files and discovery.review) and review_discovery(discovery):
                dialog = DiscoveryDialog(parent or self.window, discovery)
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    paths = dialog.values()
            elif discovery.paths and (not review_discovery(discovery) or discovery.state == "found" and discovery.files):
                paths = discovery.paths

            def store(manager):
                manager.saves.apply_discovery(game["id"], game.get("appid") or 0, discovery, paths)
                message = "存档路径核验完成" if paths else DISCOVERY_LABELS[discovery_state(discovery)]
                return SaveResponse(message)

            self.submit("正在记录存档路径…", store, lambda *_: refreshed() if refreshed else None)

        self.network.submit(lambda manifest: self.discover_games([game], manifest), complete)

    def start_backup(self, games, refreshed=None):
        if not games or self.batch_active or self.relocating or self.restarting:
            return
        names = {game["id"]: game.get("display_name", game["name"]) for game in games}
        self.batch_active = True
        cancel = self.cancel = Event()
        self.window.record_feedback("正在检查存档路径…", page=0)
        self.window.update_actions()

        def loaded(result, error):
            if error:
                self.finish_batch(None, error, names, refreshed)
                return
            missing = result.value
            if missing and not cancel.is_set():
                self.window.record_feedback(f"正在识别 {len(missing)} 个游戏的存档路径…", page=0)
                def identified(discovered, lookup_error):
                    if lookup_error:
                        discovered = {game["id"]: Discovery((), (str(lookup_error),), state="failed")
                                      for game in missing}
                    self.run_batch(games, missing, discovered, names, cancel, refreshed)

                self.network.submit(lambda manifest: self.discover_games(missing, manifest, cancel.is_set), identified)
            else:
                self.run_batch(games, [], {}, names, cancel, refreshed)

        def inspect(manager):
            missing = []
            for game in games:
                try:
                    if manager.saves.needs_discovery(game["id"]):
                        missing.append(game)
                except (ManagerError, OSError, sqlite3.Error):
                    continue  # The per-game job reports missing or invalid records.
            return SaveResponse("存档路径已检查", missing)

        self.submit("正在检查备份配置…", inspect, loaded)

    def cancel_backup(self):
        if self.batch_active and self.cancel:
            self.cancel.set()
            self.window.record_feedback("正在取消未完成的备份…", page=0)

    def run_batch(self, games, missing, discovered, names, cancel, refreshed):
        choices = {}
        for game in missing:
            discovery = discovered.get(game["id"])
            if not discovery:
                continue
            review = review_discovery(discovery)
            if discovery.paths and (not review or discovery.state == "found" and discovery.files):
                choices[game["id"]] = discovery.paths
            elif (discovery.paths and not (discovery.files and discovery.review)
                  and len(games) == 1 and not cancel.is_set()):
                dialog = DiscoveryDialog(self.window, discovery, backup=True)
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    choices[game["id"]] = dialog.values()

        def work(manager):
            store = manager.saves
            failures = {}
            if not cancel.is_set():
                for game in missing:
                    game_id = game["id"]
                    discovery = discovered.get(game_id)
                    if discovery is None:
                        continue
                    try:
                        store.apply_discovery(game_id, game.get("appid") or 0, discovery, choices.get(game_id, ()))
                    except (ManagerError, OSError, sqlite3.Error) as exc:
                        failures[game_id] = str(exc)
            try:
                running = self.resolver().running
            except (ManagerError, OSError):
                running = lambda _appid: UNKNOWN
            outcomes = []
            for game_id in names:
                try:
                    configured = store.backup_paths(game_id)
                except (ManagerError, OSError, sqlite3.Error) as exc:
                    configured = []
                    failures[game_id] = str(exc)
                if cancel.is_set():
                    state, value = "skipped", "已取消，先前完成的备份已保留。"
                elif game_id in failures:
                    state, value = "failed", failures[game_id]
                elif game_id in discovered and game_id not in choices:
                    discovery = discovered[game_id]
                    status = discovery_state(discovery)
                    state = {"failed": "failed", "empty": "skipped"}.get(status, "pending")
                    value = "\n".join((*review_discovery(discovery), *discovery.notes)) or "请配置存档路径。"
                elif not configured:
                    state, value = "pending", "请配置存档路径。"
                else:
                    observed = discovered.get(game_id)
                    if observed and observed.files:
                        _, appid = store.game(game_id)
                        engine = LudusaviProvider(self.manifest)
                        try:
                            value = store.backup(game_id, running, cancel=cancel.is_set, discovery=observed,
                                                 rescan=lambda: engine.discover_many((appid,), cancel.is_set)[appid])
                            state = value.status
                        except (ManagerError, OSError) as exc:
                            state, value = ("skipped" if cancel.is_set() else "failed"), str(exc)
                            if state == "failed":
                                store.remember_probe(game_id, value, state)
                    else:
                        _, state, value = backup_batch(store, (game_id,), running, cancel.is_set)[0]
                        if state == "cancelled":
                            state = "skipped"
                if state in {"done", "partial"}:
                    value = "\n".join((f"已核验 {len(value.paths)} 份 ZIP · 批次 {value.id[:8]}", *value.failures))
                outcomes.append((game_id, state, value))
                self.batch_progress.emit(len(outcomes), len(names), names[game_id], state, value)
            counts = {kind: sum(state == kind for _, state, _ in outcomes)
                      for kind in ("done", "partial", "skipped", "failed", "pending")}
            return SaveResponse(f"完整 {counts['done']} · 部分成功 {counts['partial']} · 跳过 {counts['skipped']}"
                                f" · 失败 {counts['failed']} · 待处理 {counts['pending']}", outcomes)

        self.submit("正在压缩并核验存档…", work,
                    lambda value, error: self.finish_batch(value, error, names, refreshed))

    def show_progress(self, complete, total, name, state, value):
        if self.batch_active and not self.cancel.is_set():
            summary = {"done": "已校验", "partial": "部分成功", "failed": "失败", "skipped": "跳过", "pending": "待处理"}[state]
            self.window.record_feedback(f"备份进度 {complete}/{total} · {name} · {summary}", page=0)

    def finish_batch(self, result, error, names, refreshed):
        self.batch_active = False
        self.window.update_actions()
        if refreshed:
            refreshed()
        if error or result is None:
            self.window.update_status()
            return
        states = {"done": "成功", "partial": "部分成功", "failed": "失败", "skipped": "跳过", "pending": "待处理"}
        rows = [f"{names[game_id]} · {states[state]}\n{value}" for game_id, state, value in result.value]
        pending = [game_id for game_id, state, _ in result.value if state == "pending"]
        game = next((item for item in self.window.snapshot["games"] if item["id"] in pending), None)
        extra = ("管理待处理游戏", lambda: self.management(game)) if len(pending) == 1 and game else None
        self.window.record_feedback(result.message, page=0, details=lambda: show_details(
            self.window, "存档备份结果", result.message, rows, extra=extra,
        ))

    def restore(self, game, records, refreshed, parent, *, target=None):
        def complete(result, error):
            if isinstance(error, SaveConflict):
                self.conflict(game, records[0], error, self.window if getattr(parent, "closed", False) else parent)
            elif not error:
                refreshed()

        def work(manager):
            count = manager.saves.restore(game["id"], [record["id"] for record in records],
                                          self.resolver().running, target=target)
            return SaveResponse(f"已恢复并核验 {count} 个存档文件")

        self.submit("正在核验和恢复存档…", work, complete)

    def conflict(self, game, record, error, parent):
        box = MessageDialog(parent, "已有存档", str(error), tone="warning",
                            details=[str(path) for path in error.paths[:30]])
        controls, _ = box.actions(cancel="关闭")
        if error.paths:
            path = error.paths[0]
            save = controls.addButton("打开现有目录", QDialogButtonBox.ButtonRole.ActionRole)
            save.clicked.connect(lambda: self.open_directory(path, file=not path.is_dir()))
        backup = controls.addButton("打开备份目录", QDialogButtonBox.ButtonRole.ActionRole)
        backup.clicked.connect(lambda: self.open_directory(Path(record["path"]), file=True))
        export = controls.addButton("独立解压…", QDialogButtonBox.ButtonRole.ActionRole)
        export.clicked.connect(lambda: self.export_archive(game, record, parent))
        box.footer(controls)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.show()
        self.window.record_feedback("恢复已停止：目标已有存档", page=0)

    def export_archive(self, game, record, parent):
        path = QFileDialog.getExistingDirectory(parent, "选择独立的空目录")
        if path:
            self.submit("正在核验并解压备份…", lambda manager: SaveResponse(
                "备份已解压到独立目录",
                manager.saves.restore(game["id"], record["id"], self.resolver().running, export=Path(path)),
            ))

    def open_game_save(self, game):
        def done(result, error):
            if not error and result.value:
                if len(result.value) == 1:
                    root = result.value[0]
                    self.open_directory(Path(root.path), file=root.kind == "file")
                else:
                    self.management(game)
            elif not error:
                self.management(game, for_paths=True)

        self.submit("正在读取存档路径…", lambda manager: SaveResponse(
            "已读取存档路径", manager.saves.paths(game["id"])), done)

    def migrate(self):
        window = self.window
        if not window.ready or self.relocating or self.batch_active or self.network.pending or window.cloud_ui.future \
                or window.metadata and window.metadata.pending or window.actions or window.current and window.current[0]:
            window.show_problems(["请等待后台任务完成后再迁移数据目录。"])
            return
        target = QFileDialog.getExistingDirectory(window, "选择空目录作为新的软件数据目录")
        if not target or not confirm(window, "迁移软件数据",
                                    f"复制现有库到 {target}，核验成功后应用将关闭。旧目录保留，下次启动使用新目录。",
                                    "迁移数据"):
            return
        self.relocating = True
        window.pending_monitor = 0

        def completed(result, error):
            self.relocating = False
            if not error:
                self.restarting = True
                acknowledge(window, "数据目录已迁移", f"重新打开 steamX 即可使用新目录。\n{result.value}",
                            action="关闭应用")
                window.close()

        self.submit("正在复制并核验软件数据…", lambda manager: SaveResponse(
            "软件数据已迁移", relocate(manager, Path(target), self.config)), completed, mode="relocate")
