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
        # 暂停/取消/清理: 对选中任务发信号 (此前只有信号声明、无按钮, 永远发不出)
        btns = QHBoxLayout()
        self.pause_btn = QPushButton("暂停"); self.pause_btn.setAccessibleName("暂停选中任务")
        self.cancel_btn = QPushButton("取消"); self.cancel_btn.setAccessibleName("取消选中任务")
        self.clear_btn = QPushButton("清理已完成"); self.clear_btn.setAccessibleName("清理已完成任务")
        self.pause_btn.clicked.connect(lambda: self._emit_selected(self.pause_requested))
        self.cancel_btn.clicked.connect(lambda: self._emit_selected(self.cancel_requested))
        self.clear_btn.clicked.connect(self.clear_finished)
        for b in (self.pause_btn, self.cancel_btn, self.clear_btn): btns.addWidget(b)
        btns.addStretch(); lay.addLayout(btns)
        self.tree = QTreeWidget(); self.tree.setAccessibleName("任务列表")
        self.tree.setHeaderLabels(["任务", "状态", "进度", "剩余"])
        self.tree.setColumnWidth(0, 220); self.tree.setAlternatingRowColors(True)
        self.tree.setRootIsDecorated(True)  # expandable detail rows
        lay.addWidget(self.tree)
        self._items = {}
        self._handlers = {}
        self.empty_label = QLabel("暂无任务（长任务启动后在此显示）")
        self.empty_label.setAccessibleName("任务中心空状态")
        lay.addWidget(self.empty_label)

    MAX_ITEMS = 500
    _STATUS_ALIASES = {
        '完成': '完成', '已完成': '完成', '成功': '完成', 'completed': '完成',
        'complete': '完成', 'success': '完成', 'succeeded': '完成',
        'done': '完成', 'ok': '完成', 'finished': '完成',
        '失败': '失败', '已失败': '失败', '错误': '失败', 'failed': '失败',
        'failure': '失败', 'error': '失败',
        '已取消': '已取消', '取消': '已取消', 'cancelled': '已取消',
        'canceled': '已取消', 'cancel': '已取消',
        '运行': '运行', '运行中': '运行', '进行中': '运行',
        'running': '运行', 'in_progress': '运行', 'processing': '运行',
        '等待': '等待', '排队': '等待', 'pending': '等待', 'queued': '等待',
        '暂停': '暂停', '已暂停': '暂停', 'paused': '暂停',
    }

    @classmethod
    def _normalize_status(cls, status):
        """status strip+终态同义归一:' 完成 '/'completed'同为终态。"""
        _s = str(status).strip() if status is not None else ''
        return cls._STATUS_ALIASES.get(_s.lower(), _s)

    def register_handler(self, tid, pause=None, cancel=None):
        self._handlers[str(tid)]=(pause,cancel)
        while len(self._handlers) > self.MAX_ITEMS:
            self._handlers.pop(next(iter(self._handlers)))
    TERMINAL = ("完成", "失败", "已取消")
    def _emit_selected(self, signal):
        it = self.tree.currentItem()
        while it is not None and it.parent() is not None:
            it = it.parent()
        if it is not None:
            if it.text(1) in self.TERMINAL:
                self.summary.setText(f"任务已终态({it.text(1)}),不可暂停/取消")
                return
            tid = it.data(0, Qt.UserRole)
            if tid is not None:
                signal.emit(str(tid))
                h=self._handlers.get(str(tid))
                if h:
                    fn=h[0] if signal is self.pause_requested else h[1]
                    if callable(fn):
                        try: fn()
                        except Exception as e:
                            self.summary.setText(f"任务操作失败: {e}")
                            if it.childCount(): it.child(0).setText(0, f"操作失败: {e}")

    def clear_finished(self):
        for tid, it in list(self._items.items()):
            if it.text(1) in self.TERMINAL:
                self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(it))
                del self._items[tid]; self._handlers.pop(str(tid), None)
        self._refresh_summary()

    def remove(self, tid):
        self._handlers.pop(str(tid), None)
        it = self._items.pop(tid, None)
        if it is not None:
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(it))
            self._refresh_summary()

    def upsert(self, tid, title, progress=0, status="运行", eta="", detail=""):
        status = self._normalize_status(status)
        # 进度拒bool/字符串(True/'50'不冒充50%),钳位0-100并取整
        if isinstance(progress, bool) or isinstance(progress, (str, bytes)):
            progress = None
        else:
            try:
                _pf = float(progress)
                progress = int(round(_pf)) if _pf == _pf and abs(_pf) != float('inf') else None
            except (TypeError, ValueError, OverflowError):
                progress = None
        _prog_txt = f"{max(0, min(100, progress))}%" if progress is not None else "—"
        progress = max(0, min(100, progress)) if progress is not None else 0
        it = self._items.get(tid)
        if it is None and len(self._items) >= self.MAX_ITEMS and not any(i.text(1) in self.TERMINAL for i in self._items.values()):
            return  # 全运行态达上限拒绝新任务,防无界
        if it is None:
            it = QTreeWidgetItem([title, status, _prog_txt, eta])
            it.setData(0, Qt.UserRole, tid); self.tree.addTopLevelItem(it)
            child = QTreeWidgetItem([detail or "—", "", "", ""])
            it.addChild(child); self._items[tid] = it
            # 终态任务保留上限,防长会话item/handler无界累积
            _term=[t for t,i in self._items.items() if i.text(1) in self.TERMINAL]
            while len(self._items) > self.MAX_ITEMS and _term:
                _old=_term.pop(0); _it=self._items.pop(_old)
                self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(_it))
                self._handlers.pop(str(_old), None)
        elif it.text(1) in self.TERMINAL and status not in self.TERMINAL:
            return  # 终态不复活
        else:
            it.setText(0, title); it.setText(1, status)
            it.setText(2, _prog_txt); it.setText(3, eta)
            if detail and it.childCount(): it.child(0).setText(0, detail)
        self._refresh_summary()

    def _refresh_summary(self):
        run = sum(1 for i in self._items.values() if i.text(1) == "运行")
        done = sum(1 for i in self._items.values() if i.text(1) == "完成")
        self.summary.setText(f"{run} 运行 · {done} 完成")
        if hasattr(self,'empty_label'): self.empty_label.setVisible(not self._items)
