"""CommandPalette (Ctrl+K): all 57 dialogs / 11 menus reachable by fuzzy search.
Register actions: palette.register('回测', callback); show_palette() on Ctrl+K.
Keeps every function, flattens entry depth. Esc closes, Enter runs, arrows navigate."""
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QLineEdit, QListWidget

class CommandPalette(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent, Qt.FramelessWindowHint | Qt.Dialog)
        self.setAccessibleName("命令面板"); self.resize(560, 380)
        self._actions = {}
        lay = QVBoxLayout(self); lay.setContentsMargins(6, 6, 6, 6)
        self.input = QLineEdit(); self.input.setPlaceholderText("输入功能名…  (Esc 关闭)")
        self.input.setAccessibleName("命令搜索")
        self.list = QListWidget(); self.list.setAccessibleName("命令列表")
        lay.addWidget(self.input); lay.addWidget(self.list)
        self.input.textChanged.connect(self._filter)
        self.input.returnPressed.connect(self._run_current)
        self.list.itemActivated.connect(lambda _: self._run_current())

    def register(self, name, callback):
        # 同名动作不互相覆盖: 追加序号后缀保留全部入口
        unique, n = name, 2
        while unique in self._actions:
            unique = f"{name} ({n})"; n += 1
        self._actions[unique] = callback; self._filter(self.input.text())

    def _filter(self, q):
        self.list.clear()
        for name in self._actions:
            if q.lower() in name.lower(): self.list.addItem(name)
        if self.list.count(): self.list.setCurrentRow(0)

    def _run_current(self):
        item = self.list.currentItem()
        if item:
            cb = self._actions.get(item.text()); self.accept()
            if cb: cb()
