"""台账迭代10回归: 调度器启停真实状态 + deprecated占位出站中和。"""
import pathlib
from unittest.mock import MagicMock

from core.services.incremental_update_scheduler import IncrementalUpdateScheduler

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _scheduler():
    sched = IncrementalUpdateScheduler.__new__(IncrementalUpdateScheduler)
    sched.running = False
    sched.executor = MagicMock()
    sched.executor._shutdown = False
    sched.check_timer = None
    return sched


def test_start_scheduler_failure_returns_false():
    sched = _scheduler()
    sched._ensure_check_timer = MagicMock(side_effect=RuntimeError("timer boom"))
    assert sched.start_scheduler() is False
    assert sched.running is False


def test_start_stop_scheduler_roundtrip():
    sched = _scheduler()
    sched._ensure_check_timer = MagicMock()
    sched._save_tasks = MagicMock()
    assert sched.start_scheduler() is True
    assert sched.running is True
    assert sched.start_scheduler() is True  # 已运行幂等
    assert sched.stop_scheduler() is True
    assert sched.running is False


def test_deprecated_cloud_placeholder_no_outbound():
    from unittest.mock import MagicMock, patch
    import gui.dialogs._deprecated.database_admin_dialog as mod
    assert not hasattr(mod, "requests")
    dlg = mod.DatabaseAdminDialog.__new__(mod.DatabaseAdminDialog)
    with patch.object(mod, "QMessageBox") as box:
        dlg.upload_permissions_to_cloud()
        dlg.download_permissions_from_cloud()
    titles = [c[0][1] for c in box.warning.call_args_list]
    assert titles == ["未接入", "未接入"]
    box.information.assert_not_called()
