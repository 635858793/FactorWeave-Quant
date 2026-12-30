"""迭代42: trailing降级透传/风险未评估/多因子新鲜度/分布式假终止/情绪中性。"""
import asyncio, math, time
import numpy as np, pandas as pd
import pytest


def _kdata(n=30, nan=False):
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=n)
    v = [np.nan]*n if nan else [10+0.01*i for i in range(n)]
    return pd.DataFrame({'date': dates, 'open': v, 'high': v, 'low': v,
                         'close': v, 'volume': [1000]*n})


def test_nan_kline_stop_degraded_not_adaptive():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor()
    stop = m.get_dynamic_stop_price('600519', 10.0, 100, data=_kdata(nan=True))
    assert stop == pytest.approx(9.8)  # 固定比例降级
    assert m.last_degraded == 'stale_or_insufficient_kline'


def test_trailing_only_synthetic_marked_and_cleared():
    from core.stop_loss import AdaptiveStopLoss
    from core.trading.position_risk_monitor import PositionRiskMonitor
    sl = AdaptiveStopLoss()
    # 1根K线: 数据驱动组件全失败, trailing现价自填
    price = sl.calculate_stop_price(_kdata(1), 10.0, {'position': 100})
    assert price is not None
    assert sl.last_degraded == 'trailing_only_synthetic'
    assert sl.last_components == ['trailing']
    m = PositionRiskMonitor()
    m.get_dynamic_stop_price('600519', 10.0, 100, data=_kdata(nan=True))
    assert m.last_degraded is not None
    m.get_dynamic_stop_price('600519', 10.3, 100, data=_kdata())
    assert m.last_degraded is None  # 成功清除残留标记


def test_nan_price_no_nan_stop():
    from core.trading.position_risk_monitor import PositionRiskMonitor
    m = PositionRiskMonitor()
    assert m.get_dynamic_stop_price('600519', float('nan'), 100, data=_kdata()) == 0.0
    assert m.last_degraded == 'invalid_price'
    assert m.get_dynamic_take_profit('600519', float('inf'), 100, data=_kdata()) == 0.0


def test_overall_risk_unassessed_none():
    # 无Qt实例化: 直接测纯逻辑函数体 via object.__new__
    from gui.widgets.performance.tabs.risk_control_center_tab import ModernRiskControlCenterTab
    class _Tab:
        _calculate_overall_risk=ModernRiskControlCenterTab._calculate_overall_risk
        _get_risk_level_text=ModernRiskControlCenterTab._get_risk_level_text
    tab=_Tab()
    assert tab._calculate_overall_risk({}) is None
    assert tab._calculate_overall_risk({'未知': 5}) is None
    assert tab._calculate_overall_risk({'VaR(95%)': float('nan')}) is None
    assert tab._calculate_overall_risk({'VaR(95%)': 10.0}) == pytest.approx(10.0)
    assert tab._get_risk_level_text(None) == '未评估'


def test_risk_record_null_and_stats_skip(tmp_path):
    from datetime import datetime
    from db.models.performance_history_models import (
        PerformanceHistoryManager, RiskHistoryRecord)
    mgr = PerformanceHistoryManager(str(tmp_path/'r.sqlite'))
    rec = RiskHistoryRecord(timestamp=datetime.now(), symbol='PORTFOLIO',
        var_95=None, max_drawdown=None, volatility=0.2, beta=None,
        sharpe_ratio=None, position_risk=None, market_risk=None,
        sector_risk=None, liquidity_risk=None, credit_risk=None,
        operational_risk=None, concentration_risk=None,
        overall_risk_score=20.0, risk_level='中低风险',
        assessed=True, coverage=0.14)
    assert mgr.save_risk_record(rec) is True
    rows = mgr.get_risk_history('PORTFOLIO')
    assert rows and rows[0].var_95 is None and rows[0].assessed is True
    stats = mgr.get_risk_statistics('PORTFOLIO')
    assert stats['assessed_records'] == 1
    assert stats['avg_risk_score'] == pytest.approx(20.0)
    bad = RiskHistoryRecord(timestamp=datetime.now(), symbol='X',
        var_95=float('nan'), max_drawdown=None, volatility=None, beta=None,
        sharpe_ratio=None, position_risk=None, market_risk=None,
        sector_risk=None, liquidity_risk=None, credit_risk=None,
        operational_risk=None, concentration_risk=None,
        overall_risk_score=None, risk_level='未评估')
    assert mgr.save_risk_record(bad) is False


def test_distributed_queue_deadline_and_stop():
    from distributed_node.task_executor import TaskExecutor
    from distributed_node.api.models import TaskType, TaskStatus

    async def run():
        ex = TaskExecutor()
        ex._semaphore = asyncio.Semaphore(1)
        orig = ex._execute_custom
        async def slow(task_id, task_data):
            await asyncio.sleep(1.2)
            return {'status': 'completed'}
        ex._execute_custom = slow
        t1 = asyncio.create_task(ex.submit_task('d1', TaskType.CUSTOM, {}, timeout=5))
        await asyncio.sleep(0.05)
        t2 = asyncio.create_task(ex.submit_task('d2', TaskType.CUSTOM, {}, timeout=1))
        r2 = await t2  # 排队过期不执行
        assert r2.status == TaskStatus.CANCELLED
        assert 'deadline' in (r2.error or '')
        assert (await t1).status == TaskStatus.COMPLETED
        ex.stop_scheduler()
        with pytest.raises(RuntimeError):
            ex.enqueue_task('d3', TaskType.CUSTOM, {})
    asyncio.run(run())


def test_distributed_timeout_unknown_zombie():
    from distributed_node.task_executor import TaskExecutor
    from distributed_node.api.models import TaskType, TaskStatus

    async def run():
        ex = TaskExecutor()
        async def slow(task_id, task_data):
            await asyncio.sleep(1.3)
            return {'status': 'completed'}
        ex._execute_custom = slow
        t0 = time.monotonic()
        r = await ex.submit_task('z1', TaskType.CUSTOM, {}, timeout=1)
        # 不假终止: 等底层真结束才返回, 状态 timeout_unknown
        assert time.monotonic() - t0 >= 1.25
        assert r.status == TaskStatus.TIMEOUT_UNKNOWN
        assert 'z1' not in ex.running_tasks
        ex.stop_scheduler()
    asyncio.run(run())


def test_retry_nonterminal_rejected():
    from core.services.distributed_service import DistributedService, DistributedTask
    svc = object.__new__(DistributedService)
    from core.services.distributed_service import DistributedTaskScheduler
    svc.task_scheduler = DistributedTaskScheduler()
    task = DistributedTask(task_id='a'*36, task_type='analysis', task_data={})
    task.status = 'running'
    svc.task_scheduler.running_tasks[task.task_id] = task
    assert svc.retry_task(task.task_id) == ''
    task.status = 'timeout_unknown'; task.result_unknown = True
    svc.task_scheduler.completed_tasks.append(task)
    assert svc.retry_task(task.task_id) == ''
