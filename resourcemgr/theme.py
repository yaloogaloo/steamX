"""Shared Qt widget styles and monochrome line icons."""

from string import Template

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPalette, QPainter, QPen, QPixmap, QPolygonF


def icon(name: str, color: str | None = None) -> QIcon:
    color = color or token("icon")
    pixmap = QPixmap(32, 32)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
               Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)

    def line(*points):
        painter.drawPolyline(QPolygonF([QPointF(x, y) for x, y in points]))

    if name == "library":
        for x in (2.5, 6, 9.5, 13):
            line((x, 3.5), (x, 12.5))
        line((1.5, 13), (14.5, 13))
    elif name == "core":
        line((8, 1.8), (14, 5), (14, 11), (8, 14.3), (2, 11), (2, 5), (8, 1.8))
        line((2, 5), (8, 8.3), (14, 5))
        line((8, 8.3), (8, 14.3))
    elif name == "cloud":
        from PySide6.QtGui import QPainterPath

        outline = QPainterPath(QPointF(4.1, 12.4))
        outline.cubicTo(0, 12.4, 0.5, 6.8, 4.1, 7.1)
        outline.cubicTo(4.7, 2, 11.1, 1.9, 12.2, 6.6)
        outline.cubicTo(16.6, 6.5, 16.2, 12.4, 12.6, 12.4)
        outline.closeSubpath()
        painter.drawPath(outline)
    elif name == "monitor":
        painter.drawRoundedRect(QRectF(2, 2.8, 12, 8.5), 1.3, 1.3)
        line((8, 11.3), (8, 13.5))
        line((5.3, 13.5), (10.7, 13.5))
    elif name == "archive":
        painter.drawRoundedRect(QRectF(2, 3, 12, 10), 1.2, 1.2)
        line((2, 6.3), (14, 6.3))
        line((6.1, 8.9), (9.9, 8.9))
    elif name == "down":
        line((4, 6), (8, 10), (12, 6))
    elif name == "right":
        line((6, 4), (10, 8), (6, 12))
    elif name == "settings":
        for x, y in ((3.5, 6), (8, 10), (12.5, 5)):
            line((x, 2.2), (x, y - 1.1))
            painter.drawEllipse(QPointF(x, y), 1.1, 1.1)
            line((x, y + 1.1), (x, 13.8))
    elif name == "add":
        line((8, 3.3), (8, 12.7))
        line((3.3, 8), (12.7, 8))
    elif name == "refresh":
        painter.drawArc(QRectF(2.7, 2.7, 10.6, 10.6), 40 * 16, 302 * 16)
        line((10.1, 5.5), (13.9, 5.5), (13.9, 1.8))
    elif name == "search":
        painter.drawEllipse(QPointF(6.7, 6.7), 4, 4)
        line((9.7, 9.7), (13.3, 13.3))
    elif name == "globe":
        painter.drawEllipse(QRectF(2, 2, 12, 12))
        painter.drawEllipse(QRectF(5.2, 2, 5.6, 12))
        line((2, 8), (14, 8))
    elif name == "open_link":
        line((8, 3), (3, 3), (3, 13), (13, 13), (13, 8))
        line((9, 2), (14, 2), (14, 7))
        line((14, 2), (7, 9))
    elif name == "copy_link":
        painter.drawRoundedRect(QRectF(6, 6, 7, 8), 1, 1)
        line((10, 3), (3, 3), (3, 11))
    elif name == "code":
        line((5, 4), (1.8, 8), (5, 12))
        line((11, 4), (14.2, 8), (11, 12))
        line((9.6, 3), (6.4, 13))
    elif name == "document":
        line((3, 14), (3, 2), (10, 2), (13, 5), (13, 14), (3, 14))
        line((10, 2), (10, 5), (13, 5))
        line((5.5, 8), (10.5, 8))
        line((5.5, 10.7), (10.5, 10.7))
    elif name == "save":
        line((2, 2), (11, 2), (14, 5), (14, 14), (2, 14), (2, 2))
        line((5, 2), (5, 6), (10, 6), (10, 2))
        line((5, 14), (5, 9), (11, 9), (11, 14))
    elif name == "info":
        painter.drawEllipse(QRectF(2, 2, 12, 12))
        painter.drawPoint(QPointF(8, 5))
        line((8, 7.5), (8, 11))
    elif name == "trash":
        line((2.5, 4.5), (13.5, 4.5))
        line((6, 4.5), (6, 2), (10, 2), (10, 4.5))
        line((4, 4.5), (5, 14), (11, 14), (12, 4.5))
    elif name == "more":
        for x in (3, 8, 13):
            painter.drawEllipse(QPointF(x, 8), 0.52, 0.52)
    painter.end()
    return QIcon(pixmap)


# Tokens keep the light and dark palettes on the same widget rules.
TOKENS = {
    "window": ("#f3f6fa", "#212a35"),
    "text": ("#172438", "#e4ecf3"),
    "nav": ("#142235", "#18212c"),
    "brand": ("#f6f9fd", "#eaf0f8"),
    "nav_muted": ("#a9b9cc", "#a8bbce"),
    "nav_text": ("#bccbdb", "#c8d4e1"),
    "nav_hover": ("#20344b", "#2b3949"),
    "surface": ("#ffffff", "#2a3543"),
    "nav_selected": ("#253e55", "#30465b"),
    "nav_selected_text": ("#f7fbff", "#f0f5fb"),
    "nav_accent": ("#5cd4bd", "#72d1bf"),
    "nav_focus": ("#7aa4be", "#7aa4be"),
    "muted": ("#54667c", "#abbacd"),
    "error": ("#a43e26", "#f2a38c"),
    "success": ("#08796d", "#72d7bd"),
    "warning_text": ("#845518", "#edd19d"),
    "border": ("#dce4ed", "#415164"),
    "empty_text": ("#556a80", "#acbcd0"),
    "drop": ("#eaf8f5", "#294944"),
    "drop_text": ("#066355", "#b1f0de"),
    "drop_border": ("#62ae9f", "#66b6a6"),
    "control_border": ("#cbd6e3", "#54667c"),
    "hover": ("#eef4f9", "#35485c"),
    "hover_border": ("#9eafc4", "#758aa2"),
    "pressed": ("#e0eaf3", "#405873"),
    "focus": ("#127b72", "#74c2b1"),
    "disabled_text": ("#78889b", "#9bacbe"),
    "disabled": ("#f2f5f8", "#252f3b"),
    "disabled_border": ("#e0e7ee", "#38495c"),
    "primary": ("#08796d", "#22796f"),
    "primary_hover": ("#076c61", "#247165"),
    "primary_pressed": ("#05564f", "#166055"),
    "primary_focus": ("#073f46", "#77c9b9"),
    "primary_disabled_text": ("#6f8291", "#a6b6c7"),
    "primary_disabled": ("#e3eaf0", "#374454"),
    "primary_disabled_border": ("#d8e2eb", "#4a5c70"),
    "selection": ("#d6efeb", "#355f63"),
    "menu_selection": ("#e6f4f1", "#395961"),
    "menu_disabled": ("#8190a2", "#93a3b4"),
    "alternate": ("#fbfcfe", "#27323f"),
    "table_selection": ("#e2f3ef", "#375757"),
    "table_selection_text": ("#163a38", "#e0f2ee"),
    "table_hover": ("#edf4f8", "#314153"),
    "table_selection_hover": ("#d8efea", "#41646a"),
    "table_focus": ("#168477", "#62b39f"),
    "header": ("#edf2f7", "#303d4d"),
    "header_text": ("#42566d", "#c0cddd"),
    "tooltip": ("#24374c", "#141e2a"),
    "on_accent": ("#ffffff", "#ffffff"),
    "icon": ("#50647a", "#b0c5d8"),
    "arrow": ("#53677d", "#c1cfdd"),
}
BADGES = {
    "installed": (("#e3f5ed", "#176744"), ("#25483d", "#a2e5c2")),
    "inactive": (("#edf1f6", "#52657b"), ("#374555", "#c5d3e0")),
    "absent": (("#f4f6f8", "#67768a"), ("#2d3946", "#b4c3d3")),
    "changed": (("#fae8e8", "#96343d"), ("#503843", "#f2b6c3")),
    "warning": (("#f9eedc", "#845518"), ("#4e4131", "#edd19d")),
    "action": (("#eaf0f6", "#294763"), ("#384d64", "#d0e4fa")),
}

_THEME_INDEX = 0
STYLE = Template("""
QMainWindow, QDialog, QMessageBox { background: $window; color: $text; }
QWidget { color: $text; }
QFileDialog QAbstractItemView, QComboBox QAbstractItemView { background: $surface; }
QScrollBar:vertical { background: $window; width: 11px; margin: 0; border: 0; }
QScrollBar:horizontal { background: $window; height: 11px; margin: 0; border: 0; }
QScrollBar::handle { background: $hover_border; border: 2px solid $window; border-radius: 5px; min-width: 23px; min-height: 23px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QFrame#sidebar { background: $nav; }
QLabel#brand { font-size: 24px; font-weight: 700; color: $brand; }
QLabel#brandSubtitle, QLabel#version { color: $nav_muted; font-size: 12px; }
QPushButton[nav="true"] {
    text-align: left; padding: 0 12px; background: transparent; border: 1px solid transparent;
    border-radius: 7px; color: $nav_text; font-weight: 600;
}
QPushButton[nav="true"]:hover { background: $nav_hover; color: $on_accent; }
QPushButton[nav="true"]:checked { background: $nav_selected; color: $nav_selected_text; border-left: 3px solid $nav_accent; }
QPushButton[nav="true"]:focus { border-color: $nav_focus; }
QLabel#pageTitle { font-size: 24px; font-weight: 650; }
QLabel#muted, QLabel#statusMeta { color: $muted; }
QLabel#statusError { color: $error; }
QLabel#sectionTitle { font-size: 16px; font-weight: 650; }
QLabel#productTitle { font-size: 20px; font-weight: 650; }
QLabel#statNumber { font-size: 20px; font-weight: 650; }
QLabel#stateValue { font-weight: 650; }
QLabel[statusTone="success"] { color: $success; }
QLabel[statusTone="warning"] { color: $warning_text; }
QLabel[statusTone="error"] { color: $error; }
QLabel[statusTone="neutral"] { color: $muted; }
QFrame#statusTile, QLabel#pageEmblem { background: $alternate; border: 1px solid $border; border-radius: 7px; }
QPushButton[compactAction="true"] { min-height: 25px; padding: 0 8px; }
QPushButton[disclosure="true"] { text-align: left; background: transparent; border-color: transparent; }
QPushButton[disclosure="true"]:hover { background: $hover; border-color: $border; }
QTabWidget#assetTabs::pane { border: 0; border-top: 1px solid $border; }
QTabWidget#assetTabs QTabBar::tab { color: $muted; padding: 7px 15px; border-bottom: 2px solid transparent; }
QTabWidget#assetTabs QTabBar::tab:selected { color: $text; border-bottom-color: $primary; font-weight: 650; }
QTabWidget#assetTabs QTabBar::tab:hover { background: $hover; }
QProgressBar { background: $alternate; border: 0; border-radius: 3px; max-height: 5px; }
QProgressBar::chunk { background: $primary; border-radius: 3px; }
QTableWidget#assetTable { background: $surface; alternate-background-color: $alternate;
    border: 1px solid $border; border-radius: 8px; selection-background-color: $table_selection;
    selection-color: $table_selection_text; outline: 0; }
QTableWidget#assetTable::item { padding: 0 7px; }
QTableWidget#assetTable::item:hover:!selected { background: $table_hover; }
QWidget#cloudPage QHeaderView::section { padding: 0 9px; }
QWidget#cloudPage QTabWidget#assetTabs QTabBar::tab { padding: 6px 14px; }
QFrame#cloudDivider { background: $border; min-width: 1px; max-width: 1px; }
QLabel#cloudStatNumber { font-size: 18px; font-weight: 650; }
QLabel[cloudConnectionBadge="true"] { background: $alternate; border-radius: 5px; padding: 3px 7px; }
QWidget#cloudPage QPushButton[cloudMenu="true"] { padding-right: 20px; }
QWidget#cloudPage QPushButton[cloudMenu="true"]::menu-indicator { subcontrol-position: right center; right: 6px; }
QFrame#surface { background: $surface; border: 1px solid $border; border-radius: 8px; }
QFrame#statusBar { border-top: 1px solid $border; }
QDialog#appDialog { background: $window; }
QLabel#dialogHeading { font-size: 18px; font-weight: 650; }
QDialog[tone="warning"] QLabel#dialogHeading, QDialog[tone="error"] QLabel#dialogHeading { color: $error; }
QFrame#dialogDivider { background: $border; }
QDialog#appDialog QScrollArea { background: transparent; }
QDialog#appDialog QListView, QDialog#appDialog QTableView {
    background: $surface; alternate-background-color: $alternate; border: 1px solid $border;
    border-radius: 7px; selection-background-color: $table_selection;
    selection-color: $table_selection_text; outline: 0;
}
QDialog#appDialog QListView::item { padding: 4px 7px; }
QDialog#appDialog QAbstractItemView::item:hover:!selected { background: $table_hover; }
QDialog#appDialog QTableCornerButton::section { background: $header; border: 0; }
QPushButton[statusAction="true"] { min-height: 24px; padding: 0 8px; font-size: 12px; }
QPushButton[risk="true"] { color: $error; }
QLabel#emptyDrop {
    background: $surface; color: $empty_text; font-size: 14px;
}
QLabel#libraryStatus {
    background: transparent; color: $text; font-size: 14px;
}
QLabel#dropActive {
    background: $drop; color: $drop_text; border: 2px dashed $drop_border;
    border-radius: 8px; font-size: 16px; font-weight: 600;
}
QPushButton {
    min-height: 32px; padding: 0 11px; border: 1px solid $control_border;
    border-radius: 7px; background: $surface; font-weight: 550;
}
QPushButton[footerAction="true"] { padding: 0 7px; }
QPushButton:hover { background: $hover; border-color: $hover_border; }
QPushButton:pressed { background: $pressed; }
QPushButton:focus { border-color: $focus; }
QPushButton:disabled { color: $disabled_text; background: $disabled; border-color: $disabled_border; }
QPushButton[primary="true"] { color: $on_accent; background: $primary; border-color: $primary; }
QPushButton[primary="true"]:hover { background: $primary_hover; border-color: $primary_hover; }
QPushButton[primary="true"]:pressed { background: $primary_pressed; border-color: $primary_pressed; }
QPushButton[primary="true"]:focus { border-color: $primary_focus; }
QPushButton[primary="true"]:disabled { color: $primary_disabled_text; background: $primary_disabled; border-color: $primary_disabled_border; }
QLineEdit, QComboBox, QTextEdit, QPlainTextEdit {
    padding: 5px 9px; background: $surface; border: 1px solid $control_border; border-radius: 7px;
    selection-color: $text; selection-background-color: $selection;
}
QLineEdit, QComboBox { min-height: 22px; }
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus { border-color: $primary; }
QComboBox::drop-down { border: 0; width: 23px; }
QComboBox QAbstractItemView, QMenu {
    background: $surface; border: 1px solid $control_border; padding: 4px;
    selection-background-color: $menu_selection; selection-color: $text;
}
QMenu::item { padding: 6px 22px 6px 10px; }
QMenu::item:selected { background: $menu_selection; }
QMenu::item:disabled { color: $menu_disabled; }
QMenu#libraryMenu::separator { height: 1px; margin: 3px 6px; background: $border; }
QTreeView, QTableView#websiteTable {
    background: $surface; alternate-background-color: $alternate;
    border: 1px solid $border; border-radius: 8px;
    selection-background-color: $table_selection; selection-color: $table_selection_text;
    outline: 0;
}
QTreeView::item, QTableView#websiteTable::item { padding-left: 9px; }
QTreeView::item:hover, QTableView#websiteTable::item:hover { background: $table_hover; }
QTreeView::item:selected:hover, QTableView#websiteTable::item:selected:hover { background: $table_selection_hover; }
QTreeView::item:focus, QTableView#websiteTable::item:focus { border-bottom: 1px solid $table_focus; }
QHeaderView { background: $header; }
QHeaderView::section {
    color: $header_text; background: $header; padding-left: 10px;
    font-weight: 650; border: 0; border-bottom: 1px solid $border;
}
QToolTip { color: $on_accent; background: $tooltip; border: 0; padding: 4px; }
""")


def token(name):
    return TOKENS[name][_THEME_INDEX]


def badge(state):
    if state == "unreadable":
        state = "changed"
    return BADGES.get(state, BADGES["warning"])[_THEME_INDEX]


def apply_theme(application, theme):
    global _THEME_INDEX
    _THEME_INDEX = int(theme == "dark")
    application.setProperty("steamxTheme", theme)
    values = {name: pair[_THEME_INDEX] for name, pair in TOKENS.items()}
    palette = QPalette()
    for role, name in (
        (QPalette.ColorRole.Window, "window"), (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "surface"), (QPalette.ColorRole.AlternateBase, "alternate"),
        (QPalette.ColorRole.Text, "text"), (QPalette.ColorRole.Button, "surface"),
        (QPalette.ColorRole.ButtonText, "text"), (QPalette.ColorRole.Highlight, "selection"),
        (QPalette.ColorRole.HighlightedText, "text"), (QPalette.ColorRole.PlaceholderText, "muted"),
        (QPalette.ColorRole.Link, "nav_accent"), (QPalette.ColorRole.Light, "hover_border"),
        (QPalette.ColorRole.Mid, "border"), (QPalette.ColorRole.Dark, "disabled"),
    ):
        palette.setColor(role, QColor(values[name]))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(values["disabled_text"]))
    application.setPalette(palette)
    application.setStyleSheet(STYLE.substitute(values))
