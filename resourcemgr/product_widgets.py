"""Compact status and list widgets shared by asset-management pages."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHeaderView, QLabel, QProgressBar,
                               QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout)


def text(value="", role=""):
    label = QLabel(value, objectName=role)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def panel(*, compact=False):
    frame = QFrame(objectName="surface")
    layout = QVBoxLayout(frame)
    inset = 12 if compact else 16
    layout.setContentsMargins(inset, inset, inset, inset)
    layout.setSpacing(8)
    return frame, layout


def tone(label, value):
    if label.property("statusTone") != value:
        label.setProperty("statusTone", value)
        label.style().unpolish(label)
        label.style().polish(label)


def readable_size(size):
    if size is None:
        return "—"
    amount = max(0, size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.0f} B" if unit == "B" else f"{amount:.2f} {unit}"
        amount /= 1024


def meter(name):
    bar = QProgressBar(textVisible=False)
    bar.setAccessibleName(name)
    bar.setRange(0, 10000)
    bar.setValue(0)
    return bar


def ratio(bar, value, total):
    bar.setVisible(bool(total))
    if total:
        bar.setValue(round(10000 * min(value, total) / total))


def grid(headers):
    table = QTableWidget(0, len(headers), objectName="assetTable")
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(35)
    table.horizontalHeader().setFixedHeight(34)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    return table


def set_cell(table, row, column, value, *, tooltip=None):
    item = QTableWidgetItem(value)
    item.setToolTip(tooltip if tooltip is not None else value)
    if column > 0:
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    table.setItem(row, column, item)
    return item


class ElidedLabel(QLabel):
    def __init__(self):
        super().__init__()
        self.value = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def set_value(self, value):
        self.value = value
        self.setToolTip(value)
        self.setAccessibleName(value)
        self._fit()

    def _fit(self):
        super().setText(self.fontMetrics().elidedText(self.value, Qt.TextElideMode.ElideMiddle, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()
