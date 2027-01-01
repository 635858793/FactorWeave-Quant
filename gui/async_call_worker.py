"""Run a blocking callable off the UI thread with a timeout.

Replaces the `ThreadPoolExecutor + future.result()` pattern in UI
handlers, which blocks the Qt event loop for the whole call (the
thread pool bought nothing). The callable runs in a QThread; results
are delivered via signals on the UI thread. On timeout the caller is
notified and the UI stays responsive; the worker thread is kept
referenced until it actually finishes (never destroyed while running).
"""
from PyQt5.QtCore import QObject, QThread, QTimer, pyqtSignal


class _CallThread(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            self.done.emit(self._fn())
        except Exception as e:  # noqa: BLE001 - delivered to caller
            self.failed.emit(e)


class AsyncCall(QObject):
    """One in-flight async call. Keep a reference until finished."""

    def __init__(self, fn, on_done=None, on_error=None,
                 timeout_ms=120_000, parent=None):
        if isinstance(timeout_ms,bool) or not isinstance(timeout_ms,int) or timeout_ms<=0:
            raise ValueError("timeout_ms 须正整数")
        super().__init__(parent)
        self._started=False
        self._on_done = on_done
        self._on_error = on_error
        self._settled = False
        self._thread = _CallThread(fn, self)
        self._thread.done.connect(self._handle_done)
        self._thread.failed.connect(self._handle_failed)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._handle_timeout)
        self._timeout_ms = timeout_ms

    def start(self):
        if self._started:
            return self  # 重复start不重启计时
        self._started=True
        self._thread.start()
        if self._timeout_ms:
            self._timer.start(self._timeout_ms)
        return self

    @property
    def is_running(self):
        return self._thread.isRunning()

    def _settle(self):
        if self._settled:
            return False
        self._settled = True
        self._timer.stop()
        return True

    def _handle_done(self, result):
        if self._settle() and self._on_done:
            self._on_done(result)

    def _handle_failed(self, exc):
        if self._settle() and self._on_error:
            self._on_error(exc)

    def _handle_timeout(self):
        # UI is unblocked and caller is told; the thread itself keeps
        # running (cannot be safely killed) and its late result is
        # dropped via _settled.
        if self._settle() and self._on_error:
            self._on_error(TimeoutError(
                f"操作超时（{self._timeout_ms // 1000}秒），"
                "后台任务仍在运行，结果将丢弃"))


def run_async(fn, on_done=None, on_error=None, timeout_ms=120_000,
              parent=None):
    """Start `fn` off-thread; returns the AsyncCall (keep a ref)."""
    return AsyncCall(fn, on_done, on_error, timeout_ms, parent).start()
