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
        self.input.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.input and event.type()==event.KeyPress and event.key() in (Qt.Key_Down,Qt.Key_Up,Qt.Key_PageDown,Qt.Key_PageUp):
            self.keyPressEvent(event); return True
        return super().eventFilter(obj,event)

    def register(self, name, callback):
        # 同名动作不互相覆盖: 追加序号后缀保留全部入口
        unique, n = name, 2
        while unique in self._actions:
            unique = f"{name} ({n})"; n += 1
        self._actions[unique] = callback; self._filter(self.input.text())

    def _filter(self, q):
        self.list.clear(); q=q.lower()
        def fuzzy(name):
            it=iter(name.lower()); return all(c in it for c in q)
        for name in self._actions:
            if not q or fuzzy(name): self.list.addItem(name)
        if self.list.count(): self.list.setCurrentRow(0)

    def keyPressEvent(self, event):
        row=self.list.currentRow(); n=self.list.count()
        if event.key() in (Qt.Key_Down, Qt.Key_Up, Qt.Key_PageDown, Qt.Key_PageUp) and n:
            step={Qt.Key_Down:1,Qt.Key_Up:-1,Qt.Key_PageDown:10,Qt.Key_PageUp:-10}[event.key()]
            self.list.setCurrentRow(max(0,min(n-1,row+step))); event.accept(); return
        super().keyPressEvent(event)

    def _run_current(self):
        item = self.list.currentItem()
        if item:
            cb = self._actions.get(item.text()); self.accept()
            if cb: cb()
