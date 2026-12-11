"""Drive assets and transfers projected from the existing controller."""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

from PySide6.QtCore import QEvent, QRect, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFrame, QGridLayout, QHeaderView, QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QScrollArea, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
                               QTabWidget, QVBoxLayout, QWidget)

from .product_widgets import ElidedLabel, grid, meter, panel, ratio, readable_size, set_cell, text, tone
from .theme import badge, icon, token


ASSET_TYPES = {"resource": "游戏资源包", "save": "存档备份", "core": "核心包", "database": "数据库快照"}
ASSET_STATES = {"new": "未上传", "queued": "等待上传", "uploading": "上传中", "done": "已上传",
                "failed": "上传失败", "unavailable": "未上传", "missing": "云端缺失", "paused": "已暂停"}
TASK_STATES = {"queued": "等待中", "uploading": "上传中", "done": "已完成", "failed": "失败",
               "missing": "云端缺失", "downloading": "下载中", "checking": "正在入库",
               "paused": "已暂停", "cancelled": "已取消"}

LOCAL_TONES = {"已保管": "installed", "缺少原始 ZIP": "warning", "文件缺失": "warning",
               "大小不符": "warning", "无法读取": "changed", "仅云端": "inactive"}
CLOUD_TONES = {"done": "installed", "failed": "changed", "uploading": "action", "queued": "action",
               "paused": "warning", "missing": "warning", "downloading": "action", "checking": "action"}
DETAIL_ROLE = Qt.ItemDataRole.UserRole + 1
BADGE_ROLE = Qt.ItemDataRole.UserRole + 2


class AssetDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        detail, state = index.data(DETAIL_ROLE), index.data(BADGE_ROLE)
        if detail is None and not state:
            super().paint(painter, option, index)
            return
        base = QStyleOptionViewItem(option)
        self.initStyleOption(base, index)
        title, base.text = base.text, ""
        base.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, base, painter, base.widget)
        painter.save()
        painter.setClipRect(base.rect, Qt.ClipOperation.IntersectClip)
        if state:
            self.paint_badge(painter, base, title, state)
        else:
            self.paint_name(painter, base, title, detail)
        painter.restore()

    @staticmethod
    def paint_badge(painter, option, value, state):
        background, foreground = badge(state)
        metrics = option.fontMetrics
        rect = QRect(0, 0, metrics.horizontalAdvance(value) + 16, metrics.height() + 5)
        rect.moveCenter(option.rect.center())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(rect, 5, 5)
        painter.setFont(option.font)
        painter.setPen(QColor(foreground))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, value)

    @staticmethod
    def paint_name(painter, option, title, detail):
        primary, secondary = QFont(option.font), QFont(option.font)
        primary.setWeight(QFont.Weight.DemiBold)
        if secondary.pointSizeF() > 0:
            secondary.setPointSizeF(max(8, secondary.pointSizeF() - 1))
        else:
            secondary.setPixelSize(max(10, secondary.pixelSize() - 2))
        main_metrics, sub_metrics = QFontMetrics(primary), QFontMetrics(secondary)
        body = option.rect.adjusted(10, 0, -8, 0)
        height = main_metrics.height() + (sub_metrics.height() + 2 if detail else 0)
        top = body.y() + (body.height() - height) // 2
        selected = option.state & QStyle.StateFlag.State_Selected
        painter.setFont(primary)
        painter.setPen(QColor(token("table_selection_text" if selected else "text")))
        painter.drawText(body.x(), top + main_metrics.ascent(),
                         main_metrics.elidedText(title, Qt.TextElideMode.ElideRight, body.width()))
        if detail:
            painter.setFont(secondary)
            painter.setPen(QColor(token("muted")))
            painter.drawText(body.x(), top + main_metrics.height() + 2 + sub_metrics.ascent(),
                             sub_metrics.elidedText(detail, Qt.TextElideMode.ElideMiddle, body.width()))


class FeedbackLabel(QLabel):
    def __init__(self):
        super().__init__(objectName="muted")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.hide()

    def setText(self, value):
        super().setText(value)
        self.setVisible(bool(value))

    def clear(self):
        self.setText("")


@dataclass(frozen=True)
class AssetRow:
    key: str
    name: str
    kind: str
    size: int | None
    local: str
    cloud: str
    identifier: str = ""
    file_id: str = ""
    error: str = ""
    game: str = ""
    progress: int = 0


def merge_assets(local, queue, cloud, *, games=(), paused=(), reviewed=False):
    """Join by the validated asset key, using the registered File ID to select a copy."""
    registry = {row["asset_key"]: row for row in queue}
    names = {game["id"]: game.get("display_name") or game["name"] for game in games}
    app_names = {str(game["appid"]): names[game["id"]] for game in games if game.get("appid")}
    remote = {}
    for row in cloud:
        remote.setdefault(row["appProperties"]["asset"], []).append(row)
    result = []
    for asset, state in local:
        task = registry.get(asset.key)
        file_id = (task["file_id"] or "") if task else ""
        copies = remote.get(asset.key, [])
        copy = next((row for row in copies if row["id"] == file_id), None)
        if reviewed and task and task["status"] != "done":
            copy = None
        if copy is None and len(copies) == 1 and (not reviewed or not task and copies[0].get("sha256Checksum")):
            copy = copies[0]
        status = task["status"] if task else "new"
        if copy and status not in ("uploading", "queued"):
            status, file_id = "done", copy["id"]
        if copy:
            copies.remove(copy)
        if status == "queued" and asset.key in paused:
            status = "paused"
        result.append(AssetRow(asset.key, asset.name, asset.kind, asset.size if asset.path else None,
                               state, status, asset.id, file_id if status == "done" else "",
                               task["error"] if task else "", names.get(asset.game_id, asset.title),
                               task["progress"] if task else 0))
    for copies in remote.values():
        for row in copies:
            props = row["appProperties"]
            result.append(AssetRow(row["id"], row["name"], props["type"], int(props["size"]),
                                   "仅云端", "done", file_id=row["id"],
                                   game=names.get(props.get("game"), app_names.get(props.get("appid"), ""))))
    return result


def counts(rows, queue, paused=()):
    by_kind = {}
    for kind in ("resource", "save"):
        local = [row for row in rows if row.kind == kind and row.identifier]
        by_kind[kind] = (sum(row.cloud == "done" for row in local), len(local),
                         sum(row.local == "已保管" for row in local))
    waiting = sum(row["status"] == "queued" and row["asset_key"] not in paused for row in queue)
    running = sum(row["status"] == "uploading" for row in queue)
    return by_kind, waiting, running


def latest_upload(remote):
    times = [row["createdTime"] for row in remote if row.get("createdTime")]
    if times:
        try:
            return datetime.fromisoformat(max(times).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return ""


def command(label, callback, *, primary=False):
    button = QPushButton(label)
    button.setProperty("primary", primary)
    button.clicked.connect(callback)
    return button


def quota_size(size):
    value = size
    for unit in ('B', 'KB', 'MB', 'GB', 'TB', 'PB'):
        if value < 1000 or unit == 'PB':
            return f'{value:.0f}\xa0B' if unit == 'B' else f'{value:.2f}\xa0{unit}'
        value /= 1000


class CloudPage(QWidget):
    summary_changed = Signal()

    def __init__(self, controller):
        super().__init__(objectName="cloudPage")
        self.ui = controller
        self.rows = []
        self.connected = self.busy = False
        self.asset_signature = self.task_signature = None
        self.filtered_rows = []
        self.table_columns = {}
        self.column_fit = QTimer(self, singleShot=True)
        self.column_fit.timeout.connect(self.fit_tables)
        self.activity = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.connection_panel = self.connection_card()
        layout.addWidget(self.connection_panel)
        self.overview_panel = self.overview_card()
        layout.addWidget(self.overview_panel)
        self.tabs = QTabWidget(objectName="assetTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.asset_view(), "资产列表")
        self.tabs.addTab(self.task_view(), "传输任务")
        self.tabs.addTab(self.policy_view(), "备份策略")
        layout.addWidget(self.tabs, 1)

    def overview_card(self):
        frame = QFrame(objectName="surface")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(12, 7, 12, 7)
        layout.setSpacing(12)
        self.stats = {}
        definitions = (("resource", "游戏资源包已上传", "archive"), ("save", "游戏存档备份已上传", "save"),
                       ("queue", "上传队列", "cloud"))
        self.stat_icons = []
        for kind, heading, symbol in definitions:
            if self.stats:
                layout.addWidget(QFrame(objectName="cloudDivider"))
            card = QWidget()
            body = QGridLayout(card)
            body.setContentsMargins(0, 0, 0, 0)
            body.setHorizontalSpacing(7)
            body.setVerticalSpacing(0)
            glyph = text()
            self.stat_icons.append((glyph, symbol))
            body.addWidget(glyph, 0, 0)
            body.addWidget(text(heading, "muted"), 0, 1)
            number = text("—", "cloudStatNumber")
            body.addWidget(number, 1, 1)
            body.setColumnStretch(1, 1)
            self.stats[kind] = card, number
            layout.addWidget(card, 1)
        self.refresh_icons()
        return frame

    def refresh_icons(self):
        for glyph, name in self.stat_icons:
            glyph.setPixmap(icon(name).pixmap(15, 15))

    def connection_card(self):
        frame, layout = panel(compact=True)
        layout.setContentsMargins(12, 11, 12, 11)
        layout.setSpacing(5)
        top = QHBoxLayout()
        logo = QIcon(str(Path(__file__).with_name("assets") / "google-drive.png"))
        self.drive_logo = text()
        self.drive_logo.setPixmap(logo.pixmap(22, 22))
        top.addWidget(self.drive_logo)
        top.addWidget(text("Google Drive", "sectionTitle"))
        self.connection_state = text("未连接", "stateValue")
        self.connection_state.setProperty("cloudConnectionBadge", True)
        top.addWidget(self.connection_state)
        self.account = ElidedLabel()
        self.account.setObjectName("muted")
        top.addWidget(self.account, 1)
        self.connect_button = command("连接 Google Drive", self.ui.connect_account, primary=True)
        top.addWidget(self.connect_button)
        self.manage = QPushButton("连接管理")
        menu = QMenu(self.manage)
        menu.addAction("更换授权凭证…", self.ui.choose_client)
        menu.addAction("重新授权", self.ui.connect_account)
        menu.addAction("解除关联", self.ui.disconnect_account)
        self.cancel_refresh = menu.addAction("取消云端检查", self.ui.cancel_refresh)
        self.cancel_refresh.setVisible(False)
        self.manage.setMenu(menu)
        top.addWidget(self.manage)
        self.cancel_auth = command("取消授权", self.ui.pause)
        top.addWidget(self.cancel_auth)
        layout.addLayout(top)

        self.connection_details = QWidget()
        details = QHBoxLayout(self.connection_details)
        details.setContentsMargins(0, 0, 0, 0)
        details.setSpacing(14)
        self.location = text("我的云端硬盘 / steamX", "muted")
        details.addWidget(self.location)
        self.capacity = text(role="muted")
        self.capacity.setWordWrap(True)
        self.capacity_bar = meter("Google Drive 容量使用率")
        quota = QVBoxLayout()
        quota.setSpacing(3)
        quota.addWidget(self.capacity)
        quota.addWidget(self.capacity_bar)
        details.addLayout(quota, 1)
        self.drive_button = command("打开云盘", lambda: self.ui.open_folder(self.ui.root_id))
        details.addWidget(self.drive_button)
        layout.addWidget(self.connection_details)
        self.feedback = FeedbackLabel()
        layout.addWidget(self.feedback)
        self.connection("未连接")
        return frame

    @staticmethod
    def body():
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(6)
        return page, layout

    @staticmethod
    def empty(layout, message):
        label = text(message, "muted")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(label, 1)
        return label

    def asset_view(self):
        page, layout = self.body()
        tools = QHBoxLayout()
        self.search = QLineEdit(placeholderText="按资产或游戏名称搜索")
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索资产")
        self.search.textChanged.connect(self.render_assets)
        tools.addWidget(self.search, 1)
        self.kind = QComboBox()
        self.kind.setAccessibleName("资产类型")
        self.kind.addItem("全部类型", "")
        for kind, name in ASSET_TYPES.items():
            self.kind.addItem(name, kind)
        self.kind.currentIndexChanged.connect(self.render_assets)
        tools.addWidget(self.kind)
        self.refresh = command("重新检查", self.ui.browse_assets)
        tools.addWidget(self.refresh)
        self.backup_button = command("立即备份", self.ui.backup_now, primary=True)
        tools.addWidget(self.backup_button)
        layout.addLayout(tools)
        self.assets = self.make_table(("游戏及资产名称", "资产类型", "文件大小", "本地状态", "云端状态", "操作"),
                                      (158, 78, 74, 102, 98, 94))
        self.assets.itemSelectionChanged.connect(self.summary_changed.emit)
        self.assets.itemDoubleClicked.connect(self.show_asset_details)
        layout.addWidget(self.assets, 1)
        self.asset_empty = self.empty(layout, "暂无备份资产")
        return page

    def task_view(self):
        page, layout = self.body()
        bar = QHBoxLayout()
        self.task_note = text(role="muted")
        bar.addWidget(self.task_note, 1)
        self.retry = command("重试失败项", self.ui.retry_failed)
        bar.addWidget(self.retry)
        self.pause_button = command("暂停任务", self.ui.pause)
        bar.addWidget(self.pause_button)
        layout.addLayout(bar)
        self.tasks = self.make_table(("资产名称", "传输类型", "文件大小", "实际进度", "状态", "操作"),
                                     (145, 78, 74, 136, 95, 94))
        layout.addWidget(self.tasks, 1)
        self.task_empty = self.empty(layout, "暂无传输任务")
        return page

    def make_table(self, labels, minima):
        table = grid(labels)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        for index in range(len(labels)):
            alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter if not index else Qt.AlignmentFlag.AlignCenter
            table.horizontalHeaderItem(index).setTextAlignment(alignment)
        table.setItemDelegate(AssetDelegate(table))
        table.verticalHeader().setDefaultSectionSize(max(43, 2 * table.fontMetrics().height() + 9))
        self.table_columns[table.viewport()] = table, minima
        table.viewport().installEventFilter(self)
        return table

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize and watched in self.table_columns:
            self.column_fit.start(0)
        return super().eventFilter(watched, event)

    def fit_tables(self):
        for table, minima in self.table_columns.values():
            width = table.viewport().width()
            first, *minimums = minima
            content_minimums = list(minimums)
            action_col = table.columnCount() - 1
            for column in range(1, action_col):
                if table.rowCount():
                    content_minimums[column - 1] = max(content_minimums[column - 1],
                                                       table.sizeHintForColumn(column) + 2)
            for row in range(table.rowCount()):
                cell = table.cellWidget(row, action_col)
                if cell:
                    content_minimums[-1] = max(content_minimums[-1], cell.minimumSizeHint().width())
            trailing = [max(minimum, round(width * weight / 100))
                        for minimum, weight in zip(content_minimums, (12, 10, 12, 12, 10))]
            for column, size in enumerate((max(first, width - sum(trailing)), *trailing)):
                table.setColumnWidth(column, size)

    def show_asset_details(self, item):
        self.ui.asset_details(self.filtered_rows[item.row()])

    def policy_view(self):
        scroll = QScrollArea(widgetResizable=True)
        scroll.setFrameShape(scroll.Shape.NoFrame)
        page, root = self.body()
        frame, layout = panel()
        layout.addWidget(text("备份范围", "sectionTitle"))
        groups = QGridLayout()
        groups.setHorizontalSpacing(18)
        self.checkboxes = {}
        definitions = (("resource", "原始游戏资源包", "保管完整原始 ZIP"),
                       ("save", "游戏存档备份", "保管历史存档 ZIP"),
                       ("core", "原始核心组件包", "保管原始组件 ZIP"),
                       ("database", "数据库快照", "在手动备份时生成快照"))
        for index, (kind, label, description) in enumerate(definitions):
            check = QCheckBox(label)
            check.toggled.connect(lambda checked, field=kind: self.ui.preference(field, checked))
            self.checkboxes[kind] = check
            groups.addWidget(check, index // 2 * 2, index % 2)
            groups.addWidget(text(description, "muted"), index // 2 * 2 + 1, index % 2)
        groups.setColumnStretch(0, 1)
        groups.setColumnStretch(1, 1)
        layout.addLayout(groups)
        layout.addSpacing(6)
        automatic = QCheckBox("新增资产后自动上传")
        automatic.toggled.connect(lambda checked: self.ui.preference("automatic", checked))
        self.checkboxes["automatic"] = automatic
        layout.addWidget(automatic)
        layout.addWidget(text("删除本地资产后，云端备份仍会保留。", "muted"))
        root.addWidget(frame)
        frame, layout = panel(compact=True)
        self.diagnostics_toggle = toggle = QPushButton("高级设置与诊断")
        toggle.setProperty("disclosure", True)
        toggle.setCheckable(True)
        layout.addWidget(toggle)
        detail = QWidget()
        bar = QHBoxLayout(detail)
        bar.setContentsMargins(0, 0, 0, 0)
        self.verify_button = command("运行诊断…", self.ui.verify_connection)
        bar.addWidget(self.verify_button)
        self.verification = text("检查云端传输与文件完整性。", "muted")
        self.verification.setWordWrap(True)
        bar.addWidget(self.verification, 1)
        layout.addWidget(detail)
        detail.hide()
        toggle.toggled.connect(detail.setVisible)
        root.addWidget(frame)
        root.addStretch(1)
        scroll.setWidget(page)
        return scroll

    def connection(self, state, account="", quota=None, *, updated=None):
        self.connection_state.setText(state)
        tone(self.connection_state, "success" if state == "已连接" else
             "warning" if state in ("需要重新授权", "暂时不可用") else "neutral")
        self.account.set_value(account)
        self.connection_details.setVisible(state == "已连接" or quota is not None)
        self.capacity_bar.hide()
        self.capacity.setToolTip('')
        usage = quota.get("usage") if quota else None
        limit = quota.get("limit") if quota else None
        if str(usage).isascii() and str(usage).isdigit():
            used = int(usage)
            details = ["Google 账号总用量，包含 Drive、Gmail 等计入账号的服务。"]
            for field, label in (("usageInDrive", "Drive 文件用量"), ("usageInDriveTrash", "Drive 回收站用量")):
                value = str(quota.get(field))
                if value.isascii() and value.isdigit():
                    details.append(f"{label} {quota_size(int(value))}")
            if updated:
                details.append(f"最近成功查询 {updated:%Y-%m-%d %H:%M:%S}")
            self.capacity.setToolTip('\n'.join(details))
            if str(limit).isascii() and str(limit).isdigit() and int(limit) > 0:
                total = int(limit)
                ratio(self.capacity_bar, used, total)
                used_text, total_text, remaining = map(quota_size, (used, total, max(0, total - used)))
                self.capacity.setText(f"容量 {used_text} / {total_text}  ·  已用 {100 * used / total:.2f}%"
                                      f"  ·  剩余 {remaining}")
            else:
                suffix = "无容量上限" if limit is None else "容量上限未知"
                self.capacity.setText(f"已使用 {quota_size(used)} · {suffix}")
        else:
            self.capacity.setText("容量暂不可用")

    def set_data(self, rows, queue, downloads, *, connected, busy, active, paused, loaded, last):
        self.rows, self.connected, self.busy = rows, connected, busy
        summary, waiting, running = counts(rows, queue, paused)
        for kind, (done, total, eligible) in summary.items():
            card, label = self.stats[kind]
            label.setText(f"{done} / {total}" if loaded and connected else f"— / {total}" if loaded else "—")
            card.setToolTip(f"本地共 {total} 项 · 文件可读 {eligible} 项 · 缺失或不可读 {total - eligible} 项"
                            f"\n本地资产中已上传 {done} 项" if connected else "连接后可查询云端备份情况")
        card, label = self.stats["queue"]
        label.setText(str(waiting + running) if connected else "—")
        card.setToolTip(f"等待上传 {waiting} 项 · 正在上传 {running} 项\n未入队的资产可在资产列表查看。")
        self.activity = ""
        if connected:
            if active and any(row[5] in ("downloading", "checking") for row in downloads):
                self.activity = "正在下载或核验资产"
            elif running:
                self.activity = f"正在上传 {running} 项"
            elif active:
                self.activity = "正在处理备份任务"
            elif waiting:
                self.activity = f"{waiting} 项等待上传"
        self.render_assets()
        self.render_tasks(queue, downloads, active, paused, last)
        self.summary_changed.emit()

    def summary(self):
        chosen = len(self.assets.selectionModel().selectedRows())
        return f"共 {len(self.rows)} 项资产 · 显示 {len(self.filtered_rows)} 项 · 已选 {chosen} 项"

    def render_assets(self, *_):
        if not hasattr(self, "assets"):
            return
        query, kind = self.search.text().strip().casefold(), self.kind.currentData()
        rows = [row for row in self.rows if (not kind or row.kind == kind)
                and query in f"{row.name} {row.game}".casefold()]
        signature = rows, self.connected, self.busy
        if signature == self.asset_signature:
            return
        self.asset_signature = signature
        self.filtered_rows = rows
        self.assets.setVisible(bool(rows))
        self.asset_empty.setVisible(not rows)
        self.asset_empty.setText("没有匹配的资产" if query or kind else "暂无备份资产")

        def render(index, row):
            state = ASSET_STATES[row.cloud] if self.connected else "—"
            if self.connected and row.cloud == "uploading" and row.size:
                state = f"上传中 {min(100, 100 * row.progress // row.size)}%"
            game = row.game if row.kind in ("resource", "save") else ""
            name = set_cell(self.assets, index, 0, game or row.name,
                            tooltip=f"{game}\n{row.name}" if game else row.name)
            name.setData(DETAIL_ROLE, row.name if game else "")
            name.setData(Qt.ItemDataRole.AccessibleTextRole, f"{game}，{row.name}" if game else row.name)
            set_cell(self.assets, index, 1, ASSET_TYPES[row.kind])
            set_cell(self.assets, index, 2, readable_size(row.size))
            set_cell(self.assets, index, 3, row.local).setData(BADGE_ROLE, LOCAL_TONES[row.local])
            result = set_cell(self.assets, index, 4, state, tooltip=f"{state}\n{row.error}" if row.error else state)
            if self.connected:
                result.setData(BADGE_ROLE, CLOUD_TONES.get(row.cloud, "inactive"))
            options = [] if self.busy else self.ui.asset_commands(row)
            self.action_cell(self.assets, index, options, lambda: self.ui.asset_details(row), row.name)
        self.fill(self.assets, rows, render)
        self.fit_tables()
        self.summary_changed.emit()

    def render_tasks(self, queue, downloads, active, paused, last):
        items = []
        for task in queue:
            status = task["status"]
            if status not in ("queued", "uploading", "done", "failed", "missing"):
                continue
            data = json.loads(task["payload"])
            if status == "queued" and task["asset_key"] in paused:
                status = "paused"
            items.append((task["asset_key"], data["name"], "上传", data["size"],
                          task["progress"], status, task["error"], data["id"], data["kind"]))
        items.extend(downloads)
        failed = sum(row[5] == "failed" for row in items)
        self.pause_button.setVisible(active)
        self.retry.setVisible(bool(failed and self.connected and not self.busy))
        self.task_note.setText(f"{len(items)} 项传输 · {failed} 项失败" if failed else
                               f"最近备份 · {last}" if last else f"{len(items)} 项传输" if items else "")
        signature = items, self.connected, self.busy
        if signature == self.task_signature:
            return
        self.task_signature = signature
        self.tasks.setVisible(bool(items))
        self.task_empty.setVisible(not items)

        def render(index, row):
            _, name, direction, size, progress, status, error, *_ = row
            for column, value in enumerate((name, direction, readable_size(size),
                                            f"{readable_size(progress)} / {readable_size(size)}", TASK_STATES[status])):
                item = set_cell(self.tasks, index, column, value, tooltip=error if column == 4 and error else None)
                if column == 4:
                    item.setData(BADGE_ROLE, CLOUD_TONES.get(status, "inactive"))
            options = self.ui.task_commands(row) if self.connected and not self.busy else []
            if options or error:
                self.action_cell(self.tasks, index, options, lambda: self.ui.task_details(name, status, error))
        self.fill(self.tasks, items, render)
        self.fit_tables()

    @staticmethod
    def fill(table, rows, render):
        current = table.selectionModel().selectedRows()
        selected = current[0].data(Qt.ItemDataRole.UserRole) if current else None
        scroll = table.verticalScrollBar().value()
        horizontal = table.horizontalScrollBar().value()
        table.setUpdatesEnabled(False)
        with QSignalBlocker(table):
            table.setRowCount(0)
            table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                render(index, row)
                key = row.key if isinstance(row, AssetRow) else row[0]
                table.item(index, 0).setData(Qt.ItemDataRole.UserRole, key)
                if key == selected:
                    table.selectRow(index)
        table.verticalScrollBar().setValue(scroll)
        table.horizontalScrollBar().setValue(horizontal)
        table.setUpdatesEnabled(True)

    @staticmethod
    def action_cell(table, row, options, details, tooltip=""):
        if len(options) > 1:
            action = QPushButton(options[0][0])
            menu = QMenu(action)
            for name, invoke in options:
                menu.addAction(name, invoke)
            menu.addAction("查看详情", details)
            action.setMenu(menu)
        else:
            label, callback = options[0] if options else ("详情", details)
            action = command(label, callback)
        action.setProperty("compactAction", True)
        action.setProperty("cloudMenu", bool(action.menu()))
        action.setToolTip(f"{action.text()}\n{tooltip}" if tooltip else action.text())
        cell = QWidget()
        layout = QHBoxLayout(cell)
        layout.setContentsMargins(5, 0, 5, 0)
        layout.addWidget(action, 0, Qt.AlignmentFlag.AlignCenter)
        table.setCellWidget(row, table.columnCount() - 1, cell)
        action.ensurePolished()
        action.setMinimumWidth(max(76, action.sizeHint().width(), action.minimumSizeHint().width()))
