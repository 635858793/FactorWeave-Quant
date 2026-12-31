"""iter72: 订单落盘/资金部分释放/告警送达/调度取消/缓存毒化回归。"""
import threading
from types import SimpleNamespace


def _account_mgr(frozen=10.0, available=100.0, balance=110.0):
    from core.trading.account_manager import AccountManager
    mgr = AccountManager.__new__(AccountManager)
    mgr._account_lock = threading.RLock()
    acct = SimpleNamespace(account_id='a1', available_balance=available,
                           frozen_balance=frozen, balance=balance,
                           update_time=None)
    mgr._accounts = {'a1': acct}
    mgr.repository = SimpleNamespace(save_account=lambda a: True)
    mgr.event_bus = SimpleNamespace(publish=lambda *a, **k: None)
    return mgr, acct


def test_unfreeze_shortfall_no_partial_release():
    mgr, acct = _account_mgr(frozen=10.0)
    assert mgr.unfreeze_cash('a1', 50.0) is False
    assert (acct.available_balance, acct.frozen_balance) == (100.0, 10.0)
    assert mgr.unfreeze_cash('a1', 10.0) is True
    assert (acct.available_balance, acct.frozen_balance) == (110.0, 0.0)


def test_settle_shortfall_no_available_creation():
    mgr, acct = _account_mgr(frozen=10.0)
    assert mgr.settle_frozen_cash('a1', 50.0, 40.0) is False
    assert (acct.available_balance, acct.frozen_balance, acct.balance) == (100.0, 10.0, 110.0)


def test_order_cache_deepcopy_isolation():
    from core.trading.order_cache import OrderCache
    cache = OrderCache()
    order = SimpleNamespace(order_id='o1', status='PENDING', meta={'x': 1})
    cache.set(order)
    order.status = 'FILLED'; order.meta['x'] = 99
    got = cache.get('o1')
    assert got.status == 'PENDING' and got.meta == {'x': 1}
    got.status = 'CANCELLED'
    assert cache.get('o1').status == 'PENDING'


def test_eventbus_dedup_distinguishes_strategy_symbol():
    from core.events.event_bus import EventBus
    bus = EventBus.__new__(EventBus)
    base = SimpleNamespace(strategy_id='s1', symbol='600519', account_id='a1', trade_id='t1')
    other = SimpleNamespace(strategy_id='s2', symbol='000001', account_id='a1', trade_id='t1')
    assert bus._get_event_key(base) != bus._get_event_key(other)
    assert bus._get_event_key(base) == bus._get_event_key(
        SimpleNamespace(strategy_id='s1', symbol='600519', account_id='a1', trade_id='t1'))


def test_external_channel_unknown_type_and_load_failure():
    from core.services.external_alert_channels_service import ExternalAlertManager
    svc = ExternalAlertManager.__new__(ExternalAlertManager)
    assert svc._create_channel_from_config('unknown_xyz', {}) is False
    svc._config_persistence = SimpleNamespace(
        load_all_configs=lambda: {'unknown_xyz': {}}, last_load_error=None)
    assert svc.load_all_configs() is False
    assert svc.last_load_result['failed'] == ['unknown_xyz']


def test_import_config_empty_rejected(tmp_path):
    from core.importdata.import_config_manager import ImportConfigManager
    mgr = ImportConfigManager.__new__(ImportConfigManager)
    mgr._data_sources = {}; mgr._tasks = {}
    p = tmp_path / 'empty.json'; p.write_text('{}', encoding='utf-8')
    assert mgr.import_config(str(p)) is False
    assert mgr.last_import_result['error'] == 'empty_config'


def test_cron_list_range_step_match():
    from core.services.scheduled_task_executor import CronParser
    assert CronParser._match_field(3, '1-5,10', 0, 59) is True
    assert CronParser._match_field(10, '1-5,10', 0, 59) is True
    assert CronParser._match_field(7, '1-5,10', 0, 59) is False
    assert CronParser._match_field(4, '*/2,9', 0, 59) is True


def test_parameter_choices_cache_and_error_preserved():
    from core.strategy.parameter_manager import ParameterValidator, StrategyParameter
    v = ParameterValidator()
    p1 = StrategyParameter(name='mode', value='a', param_type=str, choices=['a'])
    p2 = StrategyParameter(name='mode', value='b', param_type=str, choices=['b'])
    ok1, _ = v.validate_parameter(p1, 'b')
    ok2, err2 = v.validate_parameter(p2, 'b')
    assert ok1 is False and ok2 is True
    ok3, err3 = v.validate_parameter(p1, 'b')  # 缓存命中保留失败原因
    assert ok3 is False and err3


def test_indicator_combo_empty_export_rejected(tmp_path):
    from core.indicator_combination_manager import IndicatorCombinationManager
    mgr = IndicatorCombinationManager.__new__(IndicatorCombinationManager)
    mgr._combinations = {}
    mgr._lock = threading.Lock()
    assert mgr.export_combinations(str(tmp_path / 'x.json')) is False
    assert mgr.last_export_result == {'success': False, 'exported': 0}


def test_model_current_no_db_raises_and_rolls_back():
    from core.services.model_training_service import ModelTrainingService
    svc = ModelTrainingService.__new__(ModelTrainingService)
    svc._version_lock = threading.Lock()
    svc._database_service = None
    svc._model_versions = {'v1': {'is_current': True}, 'v2': {'is_current': False}}
    svc._activate_model_file = lambda vid: True
    svc._event_bus = SimpleNamespace(publish=lambda *a, **k: None)
    try:
        svc.set_current_version('v2')
        raise AssertionError('无DB不得假成功')
    except RuntimeError:
        pass
    assert svc._model_versions['v1']['is_current'] is True
    assert svc._model_versions['v2']['is_current'] is False


def test_intelligent_cache_empty_rejected():
    from core.advanced_optimization.cache.intelligent_cache import IntelligentCache
    cache = IntelligentCache.__new__(IntelligentCache)
    assert cache.set('k', []) is False
    assert cache.set('k', None) is False


def test_check_orders_failure_not_empty_list():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc.monitor = None
    svc.reconcile_active_orders = lambda: 0
    result = svc.check_orders()
    assert result['success'] is False
    assert result['error'] == 'monitor_not_initialized'
    assert svc.last_check_error == 'monitor_not_initialized'
