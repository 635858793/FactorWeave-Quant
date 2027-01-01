# iter194 行为回归:多时间轴互核/身份canonical/回执互核/缓存预算/生命周期假成功
from datetime import datetime

import numpy as np
import pandas as pd
import pytest


def test_ultra_future_index_not_masked_by_date_col():
    from collections import OrderedDict
    import threading
    from backtest.ultra_performance_optimizer import UltraPerformanceOptimizer
    opt = UltraPerformanceOptimizer.__new__(UltraPerformanceOptimizer)
    opt.cache = OrderedDict()
    opt.cache_stats = {'hits': 0, 'misses': 0}
    opt._cache_bytes = 0
    opt.config = {'cache_size': 10, 'cache_max_bytes': 10 ** 9}
    opt._cache_lock = threading.Lock()
    base = pd.DataFrame({'close': [10., 11, 12], 'signal': [1, 0, -1],
                         'date': [20240102, 20240103, 20240104]})
    assert len(opt._preprocess_data(base.copy())) == 3  # numeric YYYYMMDD 不变1970
    future = base.copy()
    future.index = pd.to_datetime(['2099-01-01', '2099-01-02', '2099-01-03'])
    with pytest.raises(ValueError):
        opt._preprocess_data(future)


def test_memory_cache_ndarray_budget():
    from core.services.cache_service import MemoryCache, CacheConfig
    c = MemoryCache(CacheConfig(max_size=100, max_memory_mb=1))
    assert c.set('big', np.zeros(2_000_000)) is False  # 16MB 不进 1MB 预算
    assert c.set('small', np.zeros(10)) is True
    assert c.set('plain', {'a': 1}) is True


def test_fusion_missing_is_real_excluded():
    from core.ai.intelligent_selection.fusion_engine import (
        PredictionFusionEngine, ModelPrediction)
    def pred(name, md, val=10.0):
        return ModelPrediction(model_type=name, prediction_value=val, score=0.8,
                               timestamp=datetime.now(), metadata=md)
    eng = PredictionFusionEngine()
    r = eng.fuse_predictions([pred('legacy', {}),
                              pred('real', {'is_real': True, 'using_fallback': False}, 20.0)])
    assert r.contributing_models == ['real']
    r2 = eng.fuse_predictions([pred('one', {'is_real': 1, 'using_fallback': 0})])
    assert r2.contributing_models == []  # 1/0 不算显式


def test_risk_control_stop_level_canonical():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    level = rc.calculate_stop_loss('600000', 100, 1000,
                                   {'market_risk': {'volatility': 0.02, 'beta': 1.0}})
    triggered, _ = rc.check_stop_loss_trigger('600000.SH', 1000, 100, level - 0.01)
    assert triggered is True and not rc.degraded  # 裸码写入、后缀查询同键


def test_task_scheduler_interval_domain():
    from core.services.task_scheduler import TaskScheduler
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        ts = TaskScheduler(storage_path=os.path.join(d, 'tasks.json'))
        ts.register_task_executor('f', lambda data: True)
        for i, bad in enumerate((True, float('nan'), float('inf'), 1.5, '60')):
            assert ts.schedule_recurring_task(f'bad{i}', 'n', 'f', {}, bad) is False
        assert ts.schedule_recurring_task('ok', 'n', 'f', {}, 60) is True


def test_config_service_nan_rejected(tmp_path):
    from core.services.config_service import ConfigService
    cfg = ConfigService(config_file=str(tmp_path / 'cfg.json'), use_sqlite=False)
    assert cfg.set('risk.max_drawdown', float('nan')) is False
    assert cfg.set('risk.max_drawdown', 0.2) is True
    assert cfg.get('risk.max_drawdown') == 0.2


def test_enhanced_batch_empty_degraded():
    from core.signal.enhanced import EnhancedSignal
    calc = EnhancedSignal()
    out = calc.calculate_signals_batch(pd.DataFrame({'close': []}))
    assert len(out) == 0
    assert calc.degraded is True and calc.last_error == 'insufficient_data'
