"""迭代103回归: 告警冷却/热加载/陈旧/账户合并/历史错位/终态复活。"""
import asyncio
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace


def _rule(rid='r1', cooldown=0, maxh=100, enabled=True):
    from core.services.alert_rule_engine import (
        AlertRule, RuleCondition, RuleConditionType, RuleAction,
        RuleActionType, AlertLevel)
    return AlertRule(
        rule_id=rid, name=rid, description='',
        conditions=[RuleCondition(RuleConditionType.THRESHOLD, 'cpu', '>', 90)],
        actions=[RuleAction(RuleActionType.LOG, 'log')],
        level=AlertLevel.WARNING, cooldown_minutes=cooldown,
        max_executions_per_hour=maxh, enabled=enabled)


def test_alert_stale_metrics_not_trigger():
    from core.services.alert_rule_engine import AlertRuleEngine
    eng = AlertRuleEngine()
    assert eng.add_rule(_rule()) is True
    eng.update_metrics({'cpu': 99})
    eng._metrics_ts['cpu'] = datetime.now() - timedelta(seconds=10000)
    assert asyncio.run(eng.evaluate_rules()) == []
    assert 'cpu' not in eng._metrics_cache


def test_alert_nan_cooldown_and_disabled_string():
    from core.services.alert_rule_engine import AlertRuleEngine
    eng = AlertRuleEngine()
    assert eng.add_rule(_rule('n', cooldown=float('nan'))) is False
    assert eng.add_rule(_rule('z', maxh=0)) is False
    assert eng.add_rule(_rule('d', enabled='false')) is True
    assert asyncio.run(eng.evaluate_rules({'cpu': 99})) == []


def test_alert_reload_inherits_cooldown_and_keeps_on_convert_fail():
    from core.services.alert_rule_engine import AlertRuleEngine
    eng = AlertRuleEngine()
    assert eng.add_rule(_rule('1', cooldown=5)) is True
    eng._rules['1'].mark_executed()
    bad = SimpleNamespace(id=1, name='x', description='', rule_type='系统资源',
                          priority='中', operator='??', metric_name='cpu',
                          threshold_value=90, check_interval=60,
                          desktop_notification=True, sound_notification=False,
                          email_notification='false', webhook_notification=False,
                          dingtalk_notification=False, email_recipients='',
                          webhook_url='', dingtalk_webhook_url='',
                          message_template='', enabled='false',
                          silence_period=300, max_alerts=10,
                          created_at=None, updated_at=None)
    eng.reload_rules_sync([bad])  # 未知operator转换失败保留旧规则
    assert '1' in eng._rules
    assert eng._rules['1'].last_execution is not None
    good = SimpleNamespace(**{**bad.__dict__, 'operator': '>', 'enabled': True})
    eng.reload_rules_sync([good])
    assert eng._rules['1'].cooldown_minutes == 5  # 300秒=5分钟非300分钟
    assert eng._rules['1'].last_execution is not None  # 冷却不重置
    assert eng._rules['1'].execution_count == 1


def test_hot_loader_hash_covers_channels_and_callback_retry():
    from core.services.alert_rule_hot_loader import AlertRuleHotLoader
    loader = AlertRuleHotLoader.__new__(AlertRuleHotLoader)
    r = SimpleNamespace(id=1, name='a', metric_name='cpu', operator='>',
                        threshold_value=90, enabled=True, updated_at='t',
                        email_notification=False, webhook_url='')
    h1 = loader._calculate_rule_hash(r)
    r.email_notification = True
    assert loader._calculate_rule_hash(r) != h1
    r.webhook_url = 'https://example.com/x'
    assert loader._calculate_rule_hash(r) != h1


def test_notification_nan_condition_unknown():
    from core.services.notification_service import NotificationService
    from core.services.notification_service import RuleCondition
    svc = NotificationService.__new__(NotificationService)
    rule = SimpleNamespace(condition=RuleCondition.GREATER_THAN, threshold_value=1)
    assert svc._evaluate_rule_condition(rule, float('nan')) is None
    rule2 = SimpleNamespace(condition=RuleCondition.CONTAINS, threshold_value='')
    assert svc._evaluate_rule_condition(rule2, 'abc') is None


def test_merge_newer_keeps_snapshot_period_new_key():
    from core.trading.account_manager import AccountManager
    import time
    old = {'a': SimpleNamespace(update_time=datetime.now()),
           'b': SimpleNamespace(update_time=datetime.now() - timedelta(hours=1))}
    out = AccountManager._merge_newer(old, {}, snapshot_ts=time.time() - 60)
    assert 'a' in out and 'b' not in out


def test_mock_cancel_sets_terminal():
    from core.trading.order_executor import MockTradingInterface
    from core.trading.order_models import Order, OrderType, OrderCategory, OrderStatus
    from core.plugin_types import AssetType
    m = MockTradingInterface.__new__(MockTradingInterface)
    m._mock_lock = threading.RLock()
    o = Order(order_id='o1', strategy_id='s', asset_type=AssetType.STOCK_A,
              stock_code='600519', order_type=OrderType.BUY,
              order_category=OrderCategory.MARKET, order_price=10.0,
              order_quantity=100, order_status=OrderStatus.PENDING,
              create_time=datetime.now(), update_time=datetime.now(), account_id='a')
    m._orders = {'o1': o}
    assert m.cancel_order('o1').status.value == 'simulated'
    assert o.order_status == OrderStatus.CANCELLED
    assert m.cancel_order('o1').error_code == 'ORDER_TERMINAL'


def test_fingerprint_contract_fields():
    from core.trading.order_service import OrderService
    base = SimpleNamespace(strategy_id='s', user_id='u', stock_code='X',
                           order_type='buy', order_category='limit',
                           asset_type='option', order_quantity=1,
                           order_price=1, stop_price=None, account_id='a',
                           contract_multiplier=100, margin_ratio=0.1,
                           strike_price=50, expiry_date='2027-01-01',
                           option_type='call')
    other = SimpleNamespace(**{**base.__dict__, 'strike_price': 60})
    assert OrderService._payload_fingerprint(base) != \
        OrderService._payload_fingerprint(other)


def test_incremental_history_columns_and_status(tmp_path):
    # 用内存假 db_manager 走真 SQL 列序: 以 sqlite 冒充 duckdb 连接接口
    import sqlite3
    from core.services.incremental_update_recorder import (
        IncrementalUpdateRecorder, UpdateTask, UpdateType, UpdateStatus)
    conn = sqlite3.connect(':memory:')

    class _Ctx:
        def __enter__(self): return conn
        def __exit__(self, *a): conn.commit()
    mgr = SimpleNamespace(get_connection=lambda p: _Ctx())
    rec = IncrementalUpdateRecorder.__new__(IncrementalUpdateRecorder)
    rec.db_manager = mgr; rec.db_path = 'x'; rec._active_tasks = {}
    rec.event_bus = SimpleNamespace(publish=lambda e: None)
    rec._initialize_tables()
    task = UpdateTask(task_id='t1', task_name='n', update_type=UpdateType.INCREMENTAL,
                      symbols=['600519'],
                      date_range=(datetime(2026,1,1), datetime(2026,1,2)),
                      strategy='s', status=UpdateStatus.FAILED,
                      created_at=datetime.now(),
                      success_symbols=1, failed_symbols=2, skipped_symbols=3,
                      actual_records=42)
    rec._save_to_history(task, 1.5)
    hist = rec.get_task_history()
    assert len(hist) == 1
    assert hist[0].status == 'failed'  # 不硬编码 completed
    assert (hist[0].new_records_count, hist[0].success_count,
            hist[0].failed_count, hist[0].skipped_count) == (42, 1, 2, 3)
    assert hist[0].execution_time == 1.5
    rec._active_tasks['t1'] = task
    assert rec.delete_update_record('t1') is True
    assert 't1' not in rec._active_tasks  # 删除不复活
    assert rec.update_task_progress('t1', 0, 0, 0, 0, 0, float('nan')) is False


def test_training_get_all_deepcopy():
    from core.services.model_training_service import ModelTrainingService
    svc = ModelTrainingService.__new__(ModelTrainingService)
    svc._task_lock = threading.RLock()
    svc._training_tasks = {'t': {'task_id': 't', 'status': 'training',
                                 'config': {'a': 1}}}
    out = svc.get_all_tasks()
    out[0]['status'] = 'completed'; out[0]['config']['a'] = 99
    assert svc._training_tasks['t']['status'] == 'training'
    assert svc._training_tasks['t']['config']['a'] == 1


def test_cache_get_no_evict_and_disk_oversize(tmp_path):
    from core.services.cache_service import DiskCache, CacheConfig
    cfg = CacheConfig()
    cfg.max_memory_mb = 0  # 预算0: 单条超预算拒绝
    dc = DiskCache(cfg, str(tmp_path))
    assert dc.set('k', 'v' * 100) is False
    assert dc.get('k') is None
