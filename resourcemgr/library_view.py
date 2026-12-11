from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QRect, QRectF, QSize, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QHeaderView, QLabel, QStyledItemDelegate, QStyle, QStyleOptionButton,
    QStyleOptionViewItem, QTreeView,
)

from .theme import badge, token


ENTRY = Qt.ItemDataRole.UserRole
SOURCE_LABEL = ENTRY + 1
GAME, APPID, PACKAGES, LUA, MANIFEST, SAVE, ACTION = range(7)
HEADINGS = ("游戏", "AppID", "资源包", "Lua 状态", "Manifest 状态", "存档", "操作")


@dataclass(eq=False)
class Row:
    entry: dict
    parent: "Row | None" = None
    children: list = field(default_factory=list)
    source_label: str | None = None


def package_source_label(package, game):
    label = package["source_label"]
    return "待切换" if label == "待安装" and game.get("active_package_id") else label


def cover_span(cell_width: int) -> int:
    """Keep the 120px cover when the name still has a readable run of text."""
    if cell_width <= 0:
        return 0
    room = cell_width - 22 - 168
    if room >= 120:
        return 120
    if room >= 64:
        return room
    return min(64, max(0, (cell_width - 16) // 3))


class GameModel(QAbstractItemModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.root = Row({})

    def rowCount(self, parent=QModelIndex()):
        return len(self._row(parent).children) if not parent.isValid() or parent.column() == 0 else 0

    def columnCount(self, parent=QModelIndex()):
        return len(HEADINGS)

    def _row(self, index):
        return index.internalPointer() if index.isValid() else self.root

    def index(self, row, column, parent=QModelIndex()):
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        return self.createIndex(row, column, self._row(parent).children[row])

    def parent(self, index):
        row = self._row(index).parent
        if row is None or row is self.root:
            return QModelIndex()
        return self.createIndex(self.root.children.index(row), 0, row)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(HEADINGS):
            if role == Qt.ItemDataRole.DisplayRole:
                return HEADINGS[section]
            if role == Qt.ItemDataRole.TextAlignmentRole:
                return Qt.AlignmentFlag.AlignCenter if section == PACKAGES else (
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                )
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self._row(index)
        entry = row.entry
        column = index.column()
        is_game = row.parent is self.root
        if role == ENTRY:
            return entry
        if role == SOURCE_LABEL and not is_game and column == 0:
            return row.source_label
        if role == Qt.ItemDataRole.DisplayRole:
            if not is_game:
                return (entry.get("original_name") or entry["name"], "", "", entry["groups"]["A"]["label"],
                        entry["groups"]["B"]["label"], "", "操作")[column]
            pending = entry.get("active_package_id") and entry.get("selected_package_id") not in (
                None, entry["active_package_id"],
            )
            needs_source = len(entry["packages"]) > 1 and not (
                entry.get("selected_package_id") or entry.get("mixed")
            )
            suffix = " · 待切换" if pending else " · 待选来源" if needs_source else ""
            return (entry.get("display_name", entry["name"]) + suffix, str(entry.get("appid") or ""),
                    str(len(entry["packages"])),
                    entry["groups"]["A"]["label"], entry["groups"]["B"]["label"],
                    entry.get("save_status", "路径未知"), "操作")[column]
        if role == Qt.ItemDataRole.TextAlignmentRole and column == PACKAGES:
            return Qt.AlignmentFlag.AlignCenter
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == SAVE and is_game:
                return entry.get("save_tip") or entry.get("save_status")
            if column in (LUA, MANIFEST):
                group = entry["groups"]["A" if column == LUA else "B"]
                if is_game:
                    return group["label"]
                return f"{group['label']} · {group['count']} 个文件\n{group['root'] or ''}".rstrip()
            if column == 0:
                if not is_game:
                    original = entry.get("original_name")
                    text = f"{entry['name']} · {self.data(index, SOURCE_LABEL)}"
                    return f"{original}\n{text}" if original else text
                return "\n".join(dict.fromkeys(value for value in (
                    entry.get("display_name"), entry.get("official_name"), entry.get("english_name"), entry["name"],
                ) if value))
        return None

    def replace(self, games):
        self._reconcile(self.root, QModelIndex(), games)

    def _reconcile(self, parent, index, entries):
        previous = {child.entry["id"]: child for child in parent.children}
        present = {entry["id"] for entry in entries}
        for at in range(len(parent.children) - 1, -1, -1):
            if parent.children[at].entry["id"] not in present:
                self.beginRemoveRows(index, at, at)
                parent.children.pop(at)
                self.endRemoveRows()

        for at, entry in enumerate(entries):
            row = previous.get(entry["id"])
            packages = entry.get("packages", [])
            children = packages if len(packages) > 1 else []
            if row is None:
                row = Row(entry, parent)
                if parent is self.root:
                    row.children = [Row(package, row, source_label=package_source_label(package, entry))
                                    for package in children]
                else:
                    row.source_label = package_source_label(entry, parent.entry)
                self.beginInsertRows(index, at, at)
                parent.children.insert(at, row)
                self.endInsertRows()
                continue
            actual = parent.children.index(row)
            child_index = self.index(actual, 0, index)
            changed = row.entry != entry
            row.entry = entry
            if parent is self.root:
                self._reconcile(row, child_index, children)
            else:
                source_label = package_source_label(entry, parent.entry)
                changed |= row.source_label != source_label
                row.source_label = source_label
            if changed:
                self.dataChanged.emit(child_index, self.index(actual, len(HEADINGS) - 1, index))


class GameFilter(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.query = ""
        self.state = "all"

    def update_filter(self, query, state):
        self.beginFilterChange()
        self.query = query.strip().casefold()
        self.state = state
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def matches_game(self, game):
        return any(self.query in str(game.get(key) or "").casefold() for key in (
            "name", "display_name", "official_name", "english_name", "appid",
        ))

    def matches_package(self, entry):
        return any(self.query in (entry.get(key) or "").casefold() for key in ("name", "original_name"))

    def matching_packages(self, game):
        if self.matches_game(game):
            return game["packages"]
        return [entry for entry in game["packages"] if self.matches_package(entry)]

    def show_searched_children(self, game):
        return bool(self.query and not self.matches_game(game) and self.matching_packages(game))

    def filterAcceptsRow(self, row, parent):
        entry = self.sourceModel().index(row, 0, parent).data(ENTRY)
        if not entry:
            return False
        if parent.isValid():
            game = parent.data(ENTRY)
            return self.matches_game(game) or self.matches_package(entry)
        if not self.matches_game(entry) and not self.matching_packages(entry):
            return False
        states = {group["state"] for group in entry["groups"].values()} - {"absent"}
        if self.state == "abnormal":
            return any(group["abnormal"] for group in entry["groups"].values())
        if self.state == "partial":
            return states == {"inactive", "installed"} or bool(states & {"partial_install", "partial_missing"})
        if self.state in ("inactive", "installed"):
            return states == {self.state}
        if self.state == "multiple":
            return len(entry["packages"]) > 1
        if self.state == "unlinked":
            return not entry.get("appid")
        return True


class StatusDelegate(QStyledItemDelegate):
    def __init__(self, parent, covers=None):
        super().__init__(parent)
        self.covers = covers
        self.pixmaps = {}

    @staticmethod
    def radio_rect(rect):
        return QRect(rect.x() + 8, rect.center().y() - 8, 16, 16)

    def sizeHint(self, option, index):
        return QSize(0, 41 if index.parent().isValid() else 70)

    def paint_game_name(self, painter, option, index, entry):
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        name = background.text
        background.text = ""
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)

        width = cover_span(option.rect.width())
        height = width * 56 // 120 if width else 0
        cover = QRect(option.rect.x() + 6, option.rect.center().y() - height // 2, width, height)
        reference = entry.get("cover_ref")
        if reference and self.covers and reference not in self.pixmaps:
            path = self.covers.path(reference)
            pixmap = QPixmap(str(path)) if path else QPixmap()
            if len(self.pixmaps) >= 240:
                self.pixmaps.pop(next(iter(self.pixmaps)))
            self.pixmaps[reference] = pixmap

        painter.save()
        painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if width >= 24:
            painter.save()
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(cover), 5, 5)
            painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
            pixmap = self.pixmaps.get(reference)
            if pixmap is not None and not pixmap.isNull():
                painter.drawPixmap(cover, pixmap)
            else:
                fill, ink = badge("inactive")
                painter.fillRect(cover, QColor(fill))
                painter.setPen(QColor(ink))
                painter.drawText(cover, Qt.AlignmentFlag.AlignCenter, "—")
            painter.restore()
        text_rect = option.rect.adjusted(width + 16 if width >= 24 else 6, 0, -6, 0)
        painter.setFont(option.font)
        selected = option.state & QStyle.StateFlag.State_Selected
        painter.setPen(QColor(token("table_selection_text" if selected else "text")))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                         option.fontMetrics.elidedText(name, Qt.TextElideMode.ElideRight, max(0, text_rect.width())))
        painter.restore()

    @staticmethod
    def package_name_layout(rect, name, source, name_metrics, source_metrics):
        content = rect.adjusted(31, 0, -8, 0)
        source_width = source_metrics.horizontalAdvance(source)
        name = name_metrics.elidedText(name, Qt.TextElideMode.ElideRight,
                                       max(0, content.width() - source_width - 8))
        name_width = name_metrics.horizontalAdvance(name)
        name_rect = QRect(content.x(), content.y(), name_width, content.height())
        source_rect = QRect(content.x() + name_width + 8, content.y(), source_width, content.height())
        return name, name_rect, source_rect

    def paint_package_name(self, painter, option, index, entry):
        option = QStyleOptionViewItem(option)
        self.initStyleOption(option, index)
        style = option.widget.style()
        background = QStyleOptionViewItem(option)
        background.text = ""
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)

        radio = QStyleOptionButton()
        radio.rect = self.radio_rect(option.rect)
        radio.palette = option.palette
        radio.state = QStyle.StateFlag.State_Enabled
        radio.state |= QStyle.StateFlag.State_On if entry["source_selected"] else QStyle.StateFlag.State_Off
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorRadioButton, radio, painter, option.widget)

        source = index.data(SOURCE_LABEL)
        source_font = QFont(option.font)
        source_font.setPixelSize(11)
        name, name_rect, source_rect = self.package_name_layout(
            option.rect, option.text, source, option.fontMetrics, QFontMetrics(source_font),
        )
        painter.save()
        painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
        painter.setFont(option.font)
        selected = option.state & QStyle.StateFlag.State_Selected
        painter.setPen(QColor(token("table_selection_text" if selected else "text")))
        alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.drawText(name_rect, alignment, name)
        painter.setFont(source_font)
        painter.setPen(QColor(token("muted")))
        painter.drawText(source_rect, alignment, source)
        painter.restore()

    def paint(self, painter, option, index):
        column = index.column()
        entry = index.data(ENTRY)
        if column == GAME:
            if index.parent().isValid():
                self.paint_package_name(painter, option, index, entry)
            else:
                self.paint_game_name(painter, option, index, entry)
            return
        if column not in (LUA, MANIFEST, SAVE, ACTION) or column == SAVE and index.parent().isValid():
            super().paint(painter, option, index)
            return
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        background.text = ""
        option.widget.style().drawControl(QStyle.ControlElement.CE_ItemViewItem, background, painter, option.widget)
        if column == ACTION:
            text = "操作  ▾"
            fill, ink = badge("action")
        elif column == SAVE:
            text = entry.get("save_status", "路径未知")
            fill, ink = badge({"已备份": "installed", "路径失效": "missing"}.get(text, "inactive"))
        else:
            group = entry["groups"]["A" if column == LUA else "B"]
            text = group["label"]
            state = group["state"]
            fill, ink = badge("inactive" if state == "partial_install" and not group.get("abnormal", True)
                              else state)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont(option.font)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.Medium)
        painter.setFont(font)
        width = painter.fontMetrics().horizontalAdvance(text) + 17
        box = QRectF(option.rect.x() + 10, option.rect.center().y() - 11, width, 23)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(box, 6, 6)
        painter.setPen(QColor(ink))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class DropTable(QTreeView):
    archives_dropped = Signal(list, object)
    drop_target_changed = Signal()
    primary_action = Signal(object, object)
    detail_action = Signal(object)
    source_requested = Signal(str, str)

    def __init__(self, parent=None, *, covers=None):
        super().__init__(parent)
        self.setObjectName("resourceTable")
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DropOnly)
        self.setDropIndicatorShown(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setMouseTracking(True)
        self.setAlternatingRowColors(True)
        self.setIndentation(18)
        self.setUniformRowHeights(False)
        self.setExpandsOnDoubleClick(False)
        self.setItemDelegate(StatusDelegate(self, covers))
        self.library_phase = "loading"
        self.library_detail = ""
        self.header().setMinimumHeight(37)
        self.overlay = QLabel(self.viewport())
        self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.overlay.setTextFormat(Qt.TextFormat.PlainText)
        self.overlay.setWordWrap(True)
        self.overlay.hide()
        self.drag_active = False
        self.drag_position = None
        self.drag_game_id = None
        self.drag_count = 0
        self.radio_pressed = None
        self.clicked.connect(self._row_click)

    def setup_columns(self):
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column, width in ((APPID, 82), (PACKAGES, 60), (LUA, 102), (MANIFEST, 120), (SAVE, 81), (ACTION, 79)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.setColumnWidth(column, width)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "overlay"):
            self.show_overlay()

    def set_library_phase(self, phase, detail=""):
        self.library_phase = phase
        self.library_detail = detail
        self.show_overlay()

    def show_overlay(self, filtered=None):
        bounds = self.viewport().rect().adjusted(7, 7, -7, -7)
        if self.drag_active:
            name = "dropActive"
            game = self.target_game(self.drag_position)
            if (game["id"] if game else None) != self.drag_game_id:
                message = "列表位置已变化，请移动指针重新选择归属"
            elif game:
                message = f"释放以将 {self.drag_count} 个文件归入「{game.get('display_name', game['name'])}」"
            else:
                message = "释放后导入 ZIP 并识别所属游戏"
            if self.model().rowCount():
                top = bounds.top() if self.drag_position.y() > bounds.center().y() else bounds.bottom() - 40
                bounds.setTop(top)
                bounds.setHeight(41)
        elif self.library_phase == "loading":
            name = "libraryStatus"
            message = "游戏库正在加载\n正在读取本地游戏和资源包记录。"
        elif self.library_phase == "error":
            name = "libraryStatus"
            detail = (self.library_detail or "无法读取本地游戏记录。").strip()
            message = f"{detail}\n点击「刷新状态」重试。"
        elif self.model() is not None and self.model().rowCount() == 0:
            name = "emptyDrop"
            if filtered is None:
                filtered = bool(self.model().query or self.model().state != "all")
            message = "没有符合条件的游戏" if filtered else "将 ZIP 拖到这里，或点击「导入 ZIP」"
        else:
            self.overlay.hide()
            return
        if self.overlay.objectName() != name:
            self.overlay.setObjectName(name)
            self.overlay.style().unpolish(self.overlay)
            self.overlay.style().polish(self.overlay)
        self.overlay.setText(message)
        self.overlay.setGeometry(bounds)
        self.overlay.show()
        self.overlay.raise_()

    @staticmethod
    def local_paths(event):
        return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]

    def dragEnterEvent(self, event):
        self._accept_drag(event)

    def dragMoveEvent(self, event):
        self._accept_drag(event)

    def _accept_drag(self, event):
        paths = self.local_paths(event)
        if paths:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            position = event.position().toPoint()
            if not self.drag_active or position != self.drag_position:
                target = self.target_game(position)
                self.drag_game_id = target["id"] if target else None
            self.drag_active = True
            self.drag_position = position
            self.drag_count = len(paths)
            self.show_overlay()
            self.viewport().update()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.clear_drag()
        event.accept()

    def clear_drag(self):
        self.drag_active = False
        self.drag_position = None
        self.drag_game_id = None
        self.show_overlay(bool(self.model().query or self.model().state != "all"))
        self.viewport().update()

    def dropEvent(self, event):
        paths = self.local_paths(event)
        game = self.target_game(event.position().toPoint())
        target = game["id"] if game else None
        stale = not self.drag_active or target != self.drag_game_id
        self.clear_drag()
        if not paths or stale:
            event.ignore()
            if paths and stale:
                self.drop_target_changed.emit()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.archives_dropped.emit(paths, target)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.drag_active or self.drag_game_id is None:
            return
        game = self.target_game(self.drag_position)
        if not game or game["id"] != self.drag_game_id:
            return
        index = self.indexAt(self.drag_position)
        bounds = self.visualRect(index)
        bounds.setLeft(2)
        bounds.setRight(self.viewport().width() - 3)
        painter = QPainter(self.viewport())
        painter.setPen(QPen(QColor(token("drop_border")), 2))
        painter.drawRoundedRect(bounds.adjusted(0, 2, 0, -2), 5, 5)
        painter.end()

    def target_game(self, position):
        index = self.indexAt(position)
        if index.isValid():
            parent = index.parent()
            return (parent if parent.isValid() else index).data(ENTRY)
        return None

    def _row_click(self, index):
        if index.column() == ACTION:
            cell = self.visualRect(index)
            self.primary_action.emit(index, self.viewport().mapToGlobal(cell.bottomLeft()))

    def _radio_entry(self, position):
        index = self.indexAt(position)
        if (index.isValid() and index.parent().isValid() and index.column() == 0
                and StatusDelegate.radio_rect(self.visualRect(index)).contains(position)):
            entry = index.data(ENTRY)
            return entry["game_id"], entry["id"]
        return None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.radio_pressed = self._radio_entry(event.position().toPoint())
            if self.radio_pressed is not None:
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self.radio_pressed is not None and event.button() == Qt.MouseButton.LeftButton:
            pressed, self.radio_pressed = self.radio_pressed, None
            if pressed == self._radio_entry(event.position().toPoint()):
                self.source_requested.emit(*pressed)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._radio_entry(event.position().toPoint()):
            self.mousePressEvent(event)
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        index = self.currentIndex()
        if (index.isValid() and index.parent().isValid() and event.key() == Qt.Key.Key_Space
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            entry = index.data(ENTRY)
            self.source_requested.emit(entry["game_id"], entry["id"])
            event.accept()
            return
        if index.isValid() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Menu):
            if index.column() == ACTION or event.key() == Qt.Key.Key_Menu:
                cell = self.visualRect(index)
                self.primary_action.emit(index, self.viewport().mapToGlobal(cell.bottomLeft()))
            else:
                self.detail_action.emit(index)
            event.accept()
            return
        super().keyPressEvent(event)
