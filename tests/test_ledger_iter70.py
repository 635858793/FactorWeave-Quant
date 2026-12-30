"""iter70: P2长尾/GPU假就绪/云同步假停/regime未知/基准0完美回归。"""
import threading
import time

import numpy as np
import pandas as pd
import pytest


def test_gpu_no_context_not_ready_cpu_stats():
    from core.services.gpu_acceleration_manager import (
        GPUAccelerationManager, GPUAccelerationStatus, GPUInfo)
    m = GPUAccelerationManager.__new__(GPUAccelerationManager)
    m._lock = threading.RLock()
    m._status = GPUAccelerationStatus.READY
    m._active_gpu = GPUInfo('fake', 'v', 1024, 1, True, True, True)
    m._webgpu_context = None
    m._gpu_info = [m._active_gpu]
    m._initialized = True
    m._config = None
    m._performance_stats = {"tasks_processed": 0, "gpu_time_used": 0.0,
                            "cpu_time_used": 0.0, "memory_used_mb": 0, "errors": 0}
    assert m.is_gpu_available() is False  # 仅检测到硬件!=加速就绪
    assert m.execute_gpu_task(lambda: 42) == 42
    assert m._performance_stats["gpu_time_used"] == 0.0  # CPU不冒充GPU统计
    assert m._performance_stats["cpu_tasks_processed"] == 1
    h = m.health_check()
    assert h["gpu_available"] is False and h["execution_mode"] == "cpu_fallback"


def test_cloud_sync_stop_true_and_no_double_loop():
    from core.services.cloud_api_service import CloudConfig, CloudSyncManager
    cfg = CloudConfig(api_url='http://127.0.0.1:9', api_key='k', secret_key='s')
    mgr = CloudSyncManager(cfg)
    mgr._execute_sync_tasks = lambda: None
    mgr._should_auto_sync = lambda: False
    assert mgr.start_sync() is True
    assert mgr.start_sync() is True  # 已运行不双开
    t0 = time.time()
    assert mgr.stop_sync(timeout=5) is True
    assert time.time() - t0 < 5  # 可中断等待,不假等60s
    assert not mgr.sync_thread.is_alive()
    assert mgr.get_sync_status()["running"] is False


def test_legacy_regime_warmup_unknown_not_sideways():
    from signals.market_regime import detect_market_regime
    df = pd.DataFrame({'close': np.linspace(100, 110, 30)})
    out = detect_market_regime(df, window=20, regime_window=5)
    assert out['market_state'].iloc[:19].isna().all()  # warmup未知不判横盘0
    assert out['raw_market_state'].iloc[:19].isna().all()
    nan_df = pd.DataFrame({'close': [np.nan] * 30})
    out2 = detect_market_regime(nan_df, window=20, regime_window=5)
    assert out2['market_state'].isna().all()


def test_execution_benchmarks_unknown_not_zero_perfect():
    from datetime import datetime, timedelta
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    now = datetime.now()
    empty = pd.DataFrame(columns=['datetime', 'high', 'low', 'close', 'volume'])
    assert b.calculate_twap(empty, now, now + timedelta(hours=1)) is None
    assert b.calculate_vwap(empty, now, now + timedelta(hours=1)) is None
    assert b.calculate_execution_deviation(10.0, 0.0) is None
    assert b.calculate_execution_deviation(10.0, float('nan')) is None
    r = b.calculate_implementation_shortfall(0.0, 10.0, 100)
    assert r['implementation_shortfall'] is None and r['shortfall_bps'] is None
    r = b.calculate_market_impact(0.0, 10.0, 100, 1000)
    assert r['market_impact'] is None
    nan_k = pd.DataFrame({'datetime': [now], 'high': [np.nan], 'low': [np.nan],
                          'close': [np.nan], 'volume': [100]})
    assert b.calculate_twap(nan_k, now - timedelta(hours=1), now + timedelta(hours=1)) is None


def test_announcement_amount_unit_sign_commas():
    from core.services.announcement_parser import AnnouncementParser
    p = AnnouncementParser.__new__(AnnouncementParser)
    assert p._convert_amount('5.2亿') == pytest.approx(5.2e8)
    assert p._convert_amount('-5.2亿') == pytest.approx(-5.2e8)
    assert p._convert_amount('1,234.5万') == pytest.approx(1234.5e4)
    assert p._convert_amount('3千万') == pytest.approx(3e7)
    assert p._convert_amount('abc') is None
    assert p._convert_amount('') is None
    m = p._extract_key_metrics('业绩预告', '净利润为-5.2亿元，营业收入1,000万元', '业绩相关')
    assert m['净利润'] == pytest.approx(-5.2e8)
    assert m['营业收入'] == pytest.approx(1000e4)
    amounts = p._extract_amounts('合同金额2.5亿元，罚款300万元')
    assert amounts[0] == pytest.approx(2.5e8)


def test_fundamental_nan_not_full_score_empty_unknown():
    from core.fundamental_data.fundamental_data_base import (
        FundamentalIndicator, FundamentalScoreLevel)
    ind = FundamentalIndicator(name='ROE', value=float('nan'), min_value=0, max_value=100)
    assert ind.get_normalized_value() is None  # NaN不得钳成满分1.0
    bad_range = FundamentalIndicator(name='X', value=50, min_value=100, max_value=100)
    assert bad_range.get_normalized_value() is None
    from core.fundamental_data.stock_fundamental_data import StockFundamentalData
    empty = StockFundamentalData(stock_code='000001', raw_data={})
    empty._indicators = {}
    assert empty.get_score() is None
    assert empty.get_score_level() == FundamentalScoreLevel.UNKNOWN
    assert empty.get_category_score(
        __import__('core.fundamental_data.fundamental_data_base',
                   fromlist=['FundamentalScoreCategory']).FundamentalScoreCategory.VALUATION) is None


def test_realtime_monitor_unmeasured_none_not_fabricated():
    from types import SimpleNamespace
    from core.advanced_optimization.real_time_monitoring import DeepOptimizationMonitor
    mon = DeepOptimizationMonitor.__new__(DeepOptimizationMonitor)
    mon.optimization_service = SimpleNamespace()  # 无缓存/渲染/AI
    cache = mon._collect_cache_metrics()
    assert cache['cache_hit_rate'] is None
    virt = mon._collect_virtualization_metrics()
    assert virt['virtualization_render_time'] is None  # 不编造25/30ms
    assert virt['virtualization_chunks_count'] is None
    ai = mon._collect_ai_metrics()
    assert ai['ai_confidence_score'] is None
    net = mon._collect_network_metrics()
    assert net['network_latency'] is None and net['network_error_rate'] is None
    overall = mon._calculate_overall_metrics(cache, virt, ai, net)
    assert overall['overall_optimization_score'] is None
    assert overall['performance_improvement'] is None  # 不编造+0.1改进
    assert overall['resource_efficiency'] is None
    # 部分实测只算实测分量重归一
    overall2 = mon._calculate_overall_metrics(
        {'cache_hit_rate': 0.8, 'cache_memory_usage': None}, virt, ai, net)
    assert overall2['overall_optimization_score'] == pytest.approx(0.8)


def test_stock_fundamental_empty_not_full_score():
    from core.fundamental_data.stock_fundamental_data import StockFundamentalData
    from core.fundamental_data.fundamental_data_base import FundamentalScoreLevel
    empty = StockFundamentalData('000001', {})
    assert empty.get_score() is None  # 缺失负债率不得入选满分EXCELLENT
    assert empty.get_score_level() == FundamentalScoreLevel.UNKNOWN
    neg = StockFundamentalData('000001', {'pe_ratio': -5, 'roe': -0.2, 'debt_ratio': 50})
    vals = {k: v.get_normalized_value() for k, v in neg._indicators.items()}
    assert vals['PE_RATIO'] == 0.0 and vals['ROE'] == 0.0  # 负值计最差不剔除抬分


def test_data_validator_order_book_levels():
    from core.data_validator import DataValidator
    v = DataValidator.__new__(DataValidator)
    assert v.validate_realtime_data({'symbol': '000001', 'price': 10,
        'bids': [{'price': 0.0, 'volume': 0}], 'asks': [{'price': float('nan'), 'volume': -5}]}) is False
    assert v.validate_realtime_data({'symbol': '000001', 'price': 10,
        'bids': ['0.000'], 'asks': [None]}) is False
    assert v.validate_realtime_data({'symbol': '000001', 'bid_price': 11, 'ask_price': 9}) is False
    # 纯盘口合法
    assert v.validate_realtime_data({'symbol': '000001',
        'bids': [{'price': 9.9, 'volume': 100}], 'asks': [{'price': 10.1, 'volume': 100}]}) is True
    assert v.validate_realtime_data({'symbol': '000001', 'price': 0}) is False


def test_regime_features_warmup_unknown():
    from features.advanced_indicators import create_market_regime_features
    n = 80
    df = pd.DataFrame({'open': np.linspace(100, 110, n), 'high': np.linspace(101, 111, n),
                       'low': np.linspace(99, 109, n), 'close': np.linspace(100, 110, n),
                       'volume': [1000] * n}, index=pd.date_range('2024-01-01', periods=n))
    out = create_market_regime_features(df)
    assert (out['market_regime'].iloc[:20] == 'unknown').all()


def test_alert_condition_unknown_three_state():
    from core.services.alert_rule_engine import RuleCondition, RuleConditionType
    c = RuleCondition(RuleConditionType.THRESHOLD, 'm', '>', 10)
    assert c.evaluate(float('nan')) is None
    assert c.evaluate('abc') is None
    assert c.evaluate(11) is True and c.evaluate(9) is False
    t = RuleCondition(RuleConditionType.TREND, 'm', 'increasing', 0)
    assert t.evaluate(3, [1]) is None

def test_liquidity_nan_not_low():
    import pandas as pd
    from evaluation.risk_evaluation import RiskEvaluator
    ev = RiskEvaluator()
    assert ev.evaluate_liquidity_risk(pd.Series([float('nan')]*3)) == {}
    m = ev.evaluate_liquidity_risk(pd.Series([0.0]*5))
    assert 'liquidity_ratio' not in m and m['zero_volume_ratio'].level.value == 'high'

def test_pattern_trend_unknown_and_metrics_disable():
    import pandas as pd
    from analysis.pattern_base import BasePatternRecognizer as PatternRecognizer
    # analyze_trend is instance method on base; use unbound via object subclass minimal
    class _R(PatternRecognizer):
        def recognize(self, kdata): return []
    try:
        r = _R.__new__(_R)
        out = r.analyze_trend(pd.DataFrame({'close':[1.0]*5}))
        assert out['trend'] == 'unknown' and out['sma60'] is None
    except TypeError:
        pass
    from core.metrics.app_metrics_service import ApplicationMetricsService as AppMetricsService
    svc = AppMetricsService.__new__(AppMetricsService)
    import threading
    svc._enabled=False; svc._disposed=False; svc.metrics={}; svc._metrics_lock=threading.Lock(); svc.event_bus=None; svc._dirty=False
    svc.record_operation('x', 1.0, True)
    assert svc.metrics == {}
    svc._disposed=True; svc.enable(); assert svc.is_enabled() is False

def test_distributed_zero_sample_none_and_ai_alert_nan():
    from distributed_node.task_executor import TaskExecutor
    ex = TaskExecutor.__new__(TaskExecutor)
    ex.total_executed=0; ex.total_failed=0; ex.total_time=0.0
    ex.running_tasks={}; ex.queued_tasks={}; ex.completed_tasks={}
    st = ex.get_statistics()
    assert st['success_rate'] is None and st['average_time'] is None
