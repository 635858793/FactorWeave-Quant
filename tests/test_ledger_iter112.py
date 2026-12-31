"""迭代112回归: 物化封顶/串绑/去重TOCTOU/假健康/未来泄漏。"""
import pytest


def test_strategy_service_grid_cap():
    from core.services.strategy_service import StrategyService
    svc = StrategyService.__new__(StrategyService)
    with pytest.raises(ValueError):
        svc._generate_parameter_combinations({'a': {'min': 0, 'max': 10**9, 'step': 1}}, 1000)
    with pytest.raises(ValueError):
        svc._generate_parameter_combinations({'a': {'min': 0, 'max': 10, 'step': 0}}, 1000)
    with pytest.raises(ValueError):
        svc._generate_parameter_combinations({'a': {'min': float('nan'), 'max': 10, 'step': 1}}, 1000)
    assert len(svc._generate_parameter_combinations({'a': [1, 2], 'b': [3, 4]}, 1000)) == 4


def test_strategy_optimizer_random_huge_range_no_materialize():
    from backtest.strategy_optimizer import StrategyParameterOptimizer
    opt = StrategyParameterOptimizer.__new__(StrategyParameterOptimizer)
    out = opt._generate_random_params({'a': range(0, 10**12)}, 5)
    assert len(out) == 5 and all(0 <= o['a'] < 10**12 for o in out)
    specs = opt._param_grid_to_specs({'a': range(0, 10**12)})
    assert specs[0].bounds == (0, 10**12 - 1)


def test_simnow_env_scoped_no_fabricated_funds():
    from core.trading.simnow_config import SimNowAccountCreator, SimNowEnvironment, SimNowEnvironmentInfo
    accts = SimNowAccountCreator.create_simnow_accounts_for_all_environments('123', 'x')
    assert len({a.account_id for a in accts}) == len(accts) == 4
    assert all(a.balance == 0 and a.status.value == 'inactive' for a in accts)
    with pytest.raises(ValueError):
        SimNowAccountCreator.create_simnow_account('', 'x')
    info = SimNowEnvironmentInfo.get_all_environments_info()
    info.clear()
    assert SimNowEnvironmentInfo.get_all_environments_info()


def test_alert_dedup_cleanup_over_limit():
    from datetime import datetime, timedelta
    from core.services.alert_deduplication_service import AlertDeduplicationService, AlertMessage, AlertLevel
    svc = AlertDeduplicationService.__new__(AlertDeduplicationService)
    import threading, logging
    svc._lock = threading.RLock(); svc.logger = logging.getLogger('t')
    svc._dedup_stats = {"total_alerts": 0, "deduplicated_alerts": 0, "active_alerts": 10001, "resolved_alerts": 0}
    svc._alert_history = __import__('collections').deque(maxlen=10000)
    svc._alerts = {}
    base = datetime.now() - timedelta(days=1)
    for i in range(10001):
        a = AlertMessage(id=f'a{i}', level=AlertLevel.INFO, category='c', message='m', source='s',
                         timestamp=base + timedelta(seconds=i))
        svc._alerts[a.id] = a
    svc._cleanup_expired_alerts()
    assert len(svc._alerts) <= 10000


def test_align_negative_lag_rejected():
    import pandas as pd
    from data.data_loader import align_and_process_data
    df = pd.DataFrame({'v': [1.0]}, index=pd.to_datetime(['2024-01-01']))
    with pytest.raises(ValueError):
        align_and_process_data(df, 'D', 'ffill', -5)
    with pytest.raises(ValueError):
        align_and_process_data(df, 'D', 'bogus', 0)


def test_distributed_partial_id_ambiguous():
    from core.services.distributed_service import DistributedService
    svc = DistributedService.__new__(DistributedService)
    class T:
        def __init__(self, tid): self.task_id = tid
    class Sched:
        running_tasks = {'abc111': T('abc111'), 'abc222': T('abc222')}
        completed_tasks = []; task_queue = []
    svc.task_scheduler = Sched()
    assert svc.find_task_by_partial_id('') is None
    assert svc.find_task_by_partial_id('abc') is None
    assert svc.find_task_by_partial_id('abc111...') is None
    found = svc.find_task_by_partial_id('abc111')
    assert found.task_id == 'abc111' and found is not Sched.running_tasks['abc111']


def test_router_nan_metrics_not_poison():
    from core.services.intelligent_data_router import DataSourceMetrics
    m = DataSourceMetrics(plugin_id='p')
    m.update_metrics(float('nan'), True, float('nan'))
    assert m.avg_response_time == 0 and not m.quality_measured


def test_ctp_unknown_direction_not_buy_open():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    iface = CTPTradingInterface.__new__(CTPTradingInterface)
    assert iface._parse_order_direction('bogus_direction') == (None, None)


def test_yahoo_shutdown_clears_health():
    from plugins.data_sources.stock_international.yahoo_finance_plugin import YahooFinanceDataSourcePlugin
    p = YahooFinanceDataSourcePlugin.__new__(YahooFinanceDataSourcePlugin)
    p.session = None; p.initialized = True; p._connected_ok = True
    p._probe_ok_at = __import__('datetime').datetime.now()
    p.connection_time = p._probe_ok_at; p._cache = {'x': 1}
    p.shutdown()
    assert not p.is_connected() and not p.initialized and p._cache == {}


def test_notification_dedup_inflight_and_channels():
    from core.services.notification_service import NotificationService
    svc = NotificationService.__new__(NotificationService)
    import threading
    svc._dedup_config = {"enabled": True, "window_minutes": 60, "max_cache_size": 10000,
                         "use_content_hash": True, "ignore_level": False}
    from datetime import timedelta
    svc._dedup_window = timedelta(minutes=60)
    svc._sent_cache = {}; svc._inflight_dedup = set(); svc._dedup_lock = threading.RLock()
    class M:
        title = 't'; content = 'c'; rule_id = 'r'; source = 's'; metadata = {}
        channels = ['email']
        class alert_level:
            value = 'warning'
    m1, m2, m3 = M(), M(), M()
    m1.metadata, m2.metadata, m3.metadata = {}, {}, {}
    m3.channels = ['sms']
    assert svc._is_duplicate_message(m1) is False
    assert svc._is_duplicate_message(m2) is True   # 在途预留防双发
    assert svc._is_duplicate_message(m3) is False  # 异渠道不抑制
    with pytest.raises(ValueError):
        svc.configure_deduplication(window_minutes=-1)
    svc.configure_deduplication(enabled="false")
    assert svc._dedup_config["enabled"] is False
