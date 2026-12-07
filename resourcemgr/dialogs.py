"""Shared dialog chrome, localized actions and text feedback."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QFrame, QLabel, QLineEdit, QPlainTextEdit,
    QScrollArea, QVBoxLayout, QWidget,
)


def plain_label(text="", name=""):
    label = QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class AppDialog(QDialog):
    def __init__(self, parent=None, *, tone="normal", scroll=False):
        super().__init__(parent)
        self.setObjectName("appDialog")
        self.setProperty("tone", tone)
        self.shell = QVBoxLayout(self)
        self.shell.setContentsMargins(20, 16, 20, 14)
        self.shell.setSpacing(12)
        self.heading = plain_label("", "dialogHeading")
        self.windowTitleChanged.connect(self.heading.setText)
        self.shell.addWidget(self.heading)
        self.content = QWidget()
        self.body = QVBoxLayout(self.content)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(9)
        if scroll:
            region = QScrollArea(widgetResizable=True)
            region.setFrameShape(QFrame.Shape.NoFrame)
            region.setWidget(self.content)
            self.shell.addWidget(region, 1)
        else:
            self.shell.addWidget(self.content, 1)

    def form(self):
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(9)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.body.addLayout(form)
        return form

    def footer(self, widget):
        line = QFrame(objectName="dialogDivider")
        line.setFixedHeight(1)
        self.shell.addWidget(line)
        self.shell.addWidget(widget)

    def actions(self, primary=None, *, cancel="取消", risk=False):
        buttons = QDialogButtonBox()
        secondary = buttons.addButton(cancel, QDialogButtonBox.ButtonRole.RejectRole)
        buttons.rejected.connect(self.reject)
        if primary is None:
            return buttons, None
        accept = buttons.addButton(primary, QDialogButtonBox.ButtonRole.AcceptRole)
        accept.setProperty("risk" if risk else "primary", True)
        buttons.accepted.connect(self.accept)
        if risk:
            secondary.setDefault(True)
            secondary.setFocus()
        else:
            accept.setDefault(True)
        return buttons, accept


class MessageDialog(AppDialog):
    def __init__(self, parent, title, message, *, tone="normal", details=()):
        super().__init__(parent, tone=tone)
        self.setWindowTitle(title)
        self.setMinimumWidth(340)
        self.setMaximumWidth(670)
        paragraph = plain_label(message)
        paragraph.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        paragraph.setMaximumWidth(625)
        if len(message) > 360 or message.count("\n") > 5:
            paragraph = text_panel(message, height=150)
        self.body.addWidget(paragraph)
        if details:
            self.body.addWidget(text_panel("\n".join(details), height=166))


def text_panel(text, *, height=176):
    panel = QPlainTextEdit()
    panel.setReadOnly(True)
    panel.setPlainText(text)
    panel.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    panel.setFixedHeight(height)
    return panel


def confirm(parent, title, text, action):
    dialog = MessageDialog(parent, title, text, tone="warning")
    buttons, _ = dialog.actions(action, risk=True)
    dialog.footer(buttons)
    result = dialog.exec() == QDialog.DialogCode.Accepted
    dialog.deleteLater()
    return result


def acknowledge(parent, title, text, *, tone="normal", action="关闭"):
    dialog = MessageDialog(parent, title, text, tone=tone)
    buttons, _ = dialog.actions(cancel=action)
    dialog.footer(buttons)
    dialog.exec()
    dialog.deleteLater()


def text_input(parent, title, field, value):
    dialog = AppDialog(parent)
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(390)
    editor = QLineEdit(value)
    editor.selectAll()
    dialog.form().addRow(field, editor)
    buttons, save = dialog.actions("保存")
    save.setEnabled(bool(value.strip()))
    editor.textChanged.connect(lambda text: save.setEnabled(bool(text.strip())))
    dialog.footer(buttons)
    editor.setFocus()
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    text = editor.text()
    dialog.deleteLater()
    return text, accepted


def show_details(parent, title, text, details=(), *, tone="normal", extra=None):
    dialog = MessageDialog(parent, title, text, tone=tone, details=details)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    buttons, _ = dialog.actions(cancel="关闭")
    if extra:
        label, callback = extra
        open_action = buttons.addButton(label, QDialogButtonBox.ButtonRole.ActionRole)
        open_action.clicked.connect(dialog.close)
        open_action.clicked.connect(callback)
    dialog.footer(buttons)
    dialog.show()
    return dialog
