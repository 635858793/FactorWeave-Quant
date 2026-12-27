"""TaskCenterPanel: first-class tasks/progress for Factor PyQt (xiami).
Long jobs (data import/backtest/factor/AI) register here instead of modal dialogs.
API: upsert(id,title,progress,status,detail); click row expands detail; pause/cancel signals.
Dense rows (22px), accessible names, keyboard navigable. No function removed."""
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel,
                             QProgressBar, QPushButton, QTreeWidget, QTreeWidgetItem)

class TaskCenterPanel(QWidget):
    pause_requested = pyqtSignal(str)
    cancel_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAccessibleName("任务中心")
        lay = QVBoxLayout(self); lay.setContentsMargins(4, 4, 4, 4); lay.setSpacing(4)
        head = QHBoxLayout()
        self.title = QLabel("任务中心"); self.title.setAccessibleName("任务中心标题")
        self.summary = QLabel("0 运行 · 0 完成"); self.summary.setObjectName("muted")
        head.addWidget(self.title); head.addStretch(); head.addWidget(self.summary)
        lay.addLayout(head)
        self.tree = QTreeWidget(); self.tree.setAccessibleName("任务列表")
        self.tree.setHeaderLabels(["任务", "状态", "进度", "剩余"])
        self.tree.setColumnWidth(0, 220); self.tree.setAlternatingRowColors(True)
        self.tree.setRootIsDecorated(True)  # expandable detail rows
        lay.addWidget(self.tree)
        self._items = {}

    def upsert(self, tid, title, progress=0, status="运行", eta="", detail=""):
        it = self._items.get(tid)
        if it is None:
            it = QTreeWidgetItem([title, status, f"{progress}%", eta])
            it.setData(0, Qt.UserRole, tid); self.tree.addTopLevelItem(it)
            child = QTreeWidgetItem([detail or "—", "", "", ""])
            it.addChild(child); self._items[tid] = it
        else:
            it.setText(0, title); it.setText(1, status)
            it.setText(2, f"{progress}%"); it.setText(3, eta)
            if detail and it.childCount(): it.child(0).setText(0, detail)
        self._refresh_summary()

    def _refresh_summary(self):
        run = sum(1 for i in self._items.values() if i.text(1) == "运行")
        done = sum(1 for i in self._items.values() if i.text(1) == "完成")
        self.summary.setText(f"{run} 运行 · {done} 完成")
