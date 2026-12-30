"""批次10: 全新切片回归。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_limit_prices_decimal_exact():
    from core.quant_rules import limit_prices
    assert limit_prices(1.15, "920001")[0] == 1.50  # float 版曾 1.49
    assert limit_prices(1.30, "600000", is_st=True)[1] == 1.24


def test_market_now_shanghai():
    from core.quant_rules import market_now
    assert str(market_now().tzinfo) == "Asia/Shanghai"


def test_log_diagnose_off():
    for f in ("core/loguru_config.py", "utils/exception_handler.py",
              "core/loguru_manager.py"):
        src = (ROOT / f).read_text(encoding="utf-8")
        assert "diagnose=True" not in src and '"diagnose": True' not in src
    # 行为: loguru 现行 handler 均未开 diagnose(防密钥进日志)
    from loguru import logger
    handlers = logger._core.handlers.values()
    assert all(not getattr(h, '_diagnose', False) for h in handlers)


def test_scheduler_advances_next_run_on_submit():
    src = (ROOT / "core/services/incremental_update_scheduler.py").read_text(
        encoding="utf-8")
    assert "提交前先推进 next_run" in src
    assert "_shutdown" in src
    # 行为: 提交前 next_run 已推进(执行线程未跑完也不重复提交)
    import threading
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from core.services.incremental_update_scheduler import (
        IncrementalUpdateScheduler, ScheduledTask, ScheduleType)
    task = ScheduledTask(task_id="t1", name="n", symbols=["600519"],
        data_type="kline", frequency="daily", schedule_time="09:00",
        schedule_days=["Mon"], schedule_type=ScheduleType.WEEKLY,
        next_run=datetime.now() - timedelta(minutes=1))
    submitted = []
    fake = SimpleNamespace(tasks={"t1": task}, _lock=threading.RLock(),
        task_started=SimpleNamespace(emit=lambda *a: None),
        task_failed=SimpleNamespace(emit=lambda *a: None),
        executor=SimpleNamespace(submit=lambda fn, t: submitted.append(t.task_id)),
        _execute_task_in_thread=lambda t: None,
        _calculate_next_run_time=lambda t: datetime.now() + timedelta(days=7))
    IncrementalUpdateScheduler._execute_scheduled_task(fake, "t1")
    assert submitted == ["t1"]
    assert task.next_run > datetime.now() + timedelta(days=6)
