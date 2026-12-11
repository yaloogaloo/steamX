from collections import Counter
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QCompleter, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QScrollArea, QTextEdit, QVBoxLayout, QWidget,
)

from .dialogs import AppDialog, plain_label
from .service import matching_games, normalize_game_name


@dataclass(frozen=True)
class Assignment:
    game_id: str | None = None
    game_name: str | None = None


class GameField(QWidget):
    def __init__(self, games, suggested_name, changed):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.mode = QComboBox()
        self.mode.addItem("新建游戏")
        if games:
            self.mode.addItem("归入已有游戏")
        self.name = QLineEdit(suggested_name)
        self.name.setAccessibleName("新游戏名称")
        self.existing = QComboBox()
        self.existing.setAccessibleName("搜索已有游戏")
        self.existing.setEditable(True)
        self.existing.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        names = Counter(normalize_game_name(game.get("display_name", game["name"])) for game in games)
        for game in games:
            name = game.get("display_name", game["name"])
            display = game_choice(game) if names[normalize_game_name(name)] > 1 or game.get("appid") else name
            self.existing.addItem(display, game["id"])
        self.existing.setCurrentIndex(-1)
        self.existing.lineEdit().setPlaceholderText("搜索或选择游戏")
        completer = self.existing.completer()
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        layout.addWidget(self.mode)
        layout.addWidget(self.name, 1)
        layout.addWidget(self.existing, 1)
        self.existing.hide()

        def switch(index):
            self.name.setVisible(index == 0)
            self.existing.setVisible(index == 1)
            changed()

        self.mode.currentIndexChanged.connect(switch)
        self.name.textChanged.connect(changed)
        self.existing.currentTextChanged.connect(changed)

    def value(self):
        if self.mode.currentIndex() == 0:
            name = self.name.text().strip()
            return Assignment(game_name=name) if name else None
        text = self.existing.currentText()
        matches = [index for index in range(self.existing.count()) if self.existing.itemText(index) == text]
        current = self.existing.currentIndex()
        if current in matches:
            return Assignment(game_id=self.existing.itemData(current))
        if len(matches) == 1:
            return Assignment(game_id=self.existing.itemData(matches[0]))
        return None


def game_choice(game):
    appid = f"AppID {game['appid']} · " if game.get("appid") else ""
    return f"{game.get('display_name', game['name'])} · {len(game['packages'])} 包 · {appid}{game['id'][:8]}"


def assignment_warning(games, targets):
    created = [target.game_name for target in targets if target and target.game_name]
    if any(matching_games(games, name) for name in created):
        return "已存在同名游戏。请切换到「归入已有游戏」并选择目标，或修改新游戏名称。"
    if len({normalize_game_name(name) for name in created}) != len(created):
        return "多项使用了相同的新游戏名称。请分别命名，或明确勾选「全部归入同一游戏」。"
    return ""


class AssignmentDialog(AppDialog):
    def __init__(self, parent, games, items):
        super().__init__(parent)
        self.games = games
        self.setWindowTitle("选择所属游戏")
        self.setMinimumWidth(560)
        layout = self.body
        self.shared = QCheckBox("全部归入同一游戏")
        self.shared.setVisible(len(items) > 1)
        layout.addWidget(self.shared)
        self.fields = []
        rows = QWidget()
        form = QFormLayout(rows)
        for caption, suggestion in items:
            text = plain_label(caption)
            field = GameField(games, suggestion, self.update_accept)
            form.addRow(text, field)
            self.fields.append((text, field))
        if len(items) > 4:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(rows)
            layout.addWidget(scroll, 1)
            self.resize(640, 360)
        else:
            layout.addWidget(rows)
        self.warning = plain_label()
        self.warning.setObjectName("statusError")
        layout.addWidget(self.warning)
        buttons, self.confirm = self.actions("导入资源包")
        self.footer(buttons)
        self.shared.toggled.connect(self.update_accept)
        self.update_accept()

    def assignments(self):
        values = [field.value() for _, field in self.fields]
        return [values[0]] * len(values) if self.shared.isChecked() else values

    def update_accept(self):
        for text, field in self.fields[1:]:
            text.setVisible(not self.shared.isChecked())
            field.setVisible(not self.shared.isChecked())
        values = self.assignments()
        warning = assignment_warning(self.games, values[:1] if self.shared.isChecked() else values)
        self.warning.setText(warning)
        self.warning.setVisible(bool(warning))
        self.confirm.setEnabled(all(values) and not warning)


class MoveDialog(AppDialog):
    def __init__(self, parent, games, entries):
        super().__init__(parent)
        self.games = games
        self.setWindowTitle("移动资源包")
        self.setMinimumWidth(560)
        layout = self.body
        titles = {game["id"]: game for game in games}
        origins = {entry["game_id"] for entry in entries}
        layout.addWidget(plain_label(f"将 {len(entries)} 个资源包移至同一游戏"))
        summary = QTextEdit()
        summary.setReadOnly(True)
        summary.setMaximumHeight(115)
        summary.setPlainText("\n".join(f"{entry['name']}  ·  当前所属：{game_choice(titles[entry['game_id']])}"
                                       for entry in entries))
        layout.addWidget(summary)
        form = QFormLayout()
        targets = [game for game in games if origins != {game["id"]}]
        self.field = GameField(targets, entries[0]["name"] if len(entries) == 1 else "", self.update_accept)
        form.addRow("目标游戏", self.field)
        layout.addLayout(form)
        self.warning = plain_label()
        self.warning.setObjectName("statusError")
        layout.addWidget(self.warning)
        buttons, self.confirm = self.actions("移动资源包")
        self.footer(buttons)
        if targets:
            self.field.mode.setCurrentIndex(1)
        self.update_accept()

    def update_accept(self):
        value = self.field.value()
        warning = assignment_warning(self.games, [value])
        self.warning.setText(warning)
        self.warning.setVisible(bool(warning))
        self.confirm.setEnabled(value is not None and not warning)


class MergeDialog(AppDialog):
    def __init__(self, parent, games, sources, *, same_name_targets=None, steam=None):
        super().__init__(parent)
        self.games = games
        self.sources = sources
        self.rename_collision = same_name_targets is not None
        self.targets = same_name_targets if self.rename_collision else sources
        self.steam = steam
        self.setWindowTitle("AppID 已关联另一个游戏" if steam else
                            "发现同名游戏" if self.rename_collision else "合并游戏")
        self.setMinimumWidth(540)
        layout = self.body
        form = QFormLayout()
        self.target = QComboBox()
        for game in self.targets:
            self.target.addItem(game_choice(game), game["id"])
        self.target.setCurrentIndex(0 if len(self.targets) == 1 else -1)
        self.target.setPlaceholderText("选择要保留的目标游戏")
        form.addRow("合并到", self.target)
        self.name = QLineEdit()
        self.name.setPlaceholderText("留空时沿用目标游戏名称")
        if not self.rename_collision:
            form.addRow("合并后的名称", self.name)
        layout.addLayout(form)
        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(155)
        layout.addWidget(self.preview)
        self.warning = plain_label()
        self.warning.setObjectName("statusError")
        layout.addWidget(self.warning)
        buttons, self.confirm = self.actions("合并游戏", risk=True)
        self.footer(buttons)
        self.target.currentIndexChanged.connect(self.update_preview)
        self.name.textChanged.connect(self.update_preview)
        self.update_preview()

    def scope(self):
        index = self.target.currentIndex()
        target = self.targets[index] if index >= 0 else None
        scope = [*self.sources, target] if self.rename_collision and target else self.sources
        return target, scope, self.name.text().strip() or None

    def update_preview(self):
        target, scope, name = self.scope()
        count = sum(len(game["packages"]) for game in scope)
        lines = [f"{'保留' if game is target else '来源'}：{game_choice(game)}" for game in scope]
        if target:
            lines.append(f"合并后：{name or target.get('display_name', target['name'])} · {count} 个资源包")
            if self.steam:
                lines.append(f"Steam 关联：{self.steam.name} · AppID {self.steam.appid}")
        self.preview.setPlainText("\n".join(lines))
        warning = "新名称已被本次范围外的游戏使用。" if name and matching_games(
            self.games, name, excluding={game["id"] for game in scope}
        ) else ""
        self.warning.setText(warning)
        self.warning.setVisible(bool(warning))
        self.confirm.setEnabled(target is not None and not warning)
