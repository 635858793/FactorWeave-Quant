import asyncio, types
from datetime import datetime, timedelta

def test_fundamental_bare_code_mismatch_dropped_and_no_live_mutation():
    from core.services.fundamental_data_manager import FundamentalDataManager
    m = FundamentalDataManager.__new__(FundamentalDataManager)
    m._standardize_fundamental = lambda item, dt, pid: dict(item)
    m._validate_fundamental = lambda item, dt: True
    out = asyncio.run(m._process_financial_data(
        [{'symbol': '600000', 'roe': 1}, {'symbol': '000001', 'roe': 2}],
        'p', '000001.SZ', 'income_statement'))
    assert out is not None and len(out) == 1 and out.iloc[0]['roe'] == 2
    raw = [{'symbol': '600000', 'title': 'x'}, {'symbol': '000001.SZ', 'title': 'y'}, {'title': 'z'}]
    m.announcement_parser = types.SimpleNamespace(
        parse_announcement=lambda t, c: types.SimpleNamespace())
    anns = asyncio.run(m._process_announcement_data(raw, 'p', '000001.SZ'))
    assert len(anns) == 1 and 'symbol' not in raw[2]  # 无身份丢弃且活引用未被改写

def test_ctp_snapshot_first_sight_age_bounded_by_session():
    from core.trading.interfaces.ctp_trading_interface import CTPTradingInterface
    i = CTPTradingInterface.__new__(CTPTradingInterface)
    i._logged_in = True; i._snapshot_stale_seconds = 600
    i._account_snapshot_fp = None; i._account_snapshot_at = None
    i._account_snapshot_ready = False
    acc = types.SimpleNamespace(balance=1000, available=500, margin=0, frozen_margin=0)
    i._api = types.SimpleNamespace(center=types.SimpleNamespace(positions={}, account=acc))
    assert i.get_account() is None  # 无会话起点首见年龄未知
    i._session_started_at = datetime.now() - timedelta(seconds=700)
    i._account_snapshot_fp = None
    assert i.get_account() is None  # 首见以会话起点计龄已陈旧
    i._session_started_at = datetime.now()
    i._account_snapshot_fp = None
    assert i.get_account()['balance'] == 1000

def test_risk_trend_direction():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    m = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    m._get_metric_history = lambda name, limit=5: [
        {'value': v} for v in (130, 120, 110, 100, 90)]  # DESC
    assert m._calculate_trend('x', 140) == 'increasing'

def test_data_quality_dict_not_fair():
    from core.risk.data_quality_monitor import DataQualityMonitor
    q = DataQualityMonitor.__new__(DataQualityMonitor)
    q._determine_quality_level = lambda s: s
    r = q._evaluate_dict_quality({'price': -999}, 'x', {})
    assert r.overall_score <= 0.4 and r.metrics['assessed'] == 0.0 and r.issues

def test_akshare_unknown_period_rejected():
    from plugins.data_sources.stock.akshare_plugin import AKSharePlugin
    p = AKSharePlugin.__new__(AKSharePlugin)
    p.logger = types.SimpleNamespace(warning=lambda *a: None, error=lambda *a: None, info=lambda *a: None)
    df = p.get_kdata('000001', freq='bogus')
    assert df.empty and df.attrs.get('error', '').startswith('unknown_period')

def test_level2_not_claim_supported():
    from plugins.data_sources.stock.level2_realtime_plugin import PLUGIN_METADATA
    assert PLUGIN_METADATA['supported_data_types'] == []
    assert PLUGIN_METADATA['capabilities']['not_connected'] is True

def test_hot_reloader_per_strategy_lock_exists():
    from core.strategy.strategy_hot_reloader import StrategyHotReloader
    h = StrategyHotReloader.__new__(StrategyHotReloader)
    import threading
    h._lock = threading.RLock(); h._strategy_locks = {}
    assert h._strategy_lock('a') is h._strategy_lock('a')
    assert h._strategy_lock('a') is not h._strategy_lock('b')

def test_xtp_stale_generation_callback_dropped():
    from core.trading.interfaces.xtp_pro_trading_interface import XTPProTradingInterface
    i = XTPProTradingInterface.__new__(XTPProTradingInterface)
    i._session_generation = 2; i._logged_in = True; i.is_simulated = False
    called = []
    i._on_order_event_locked = lambda info: called.append(info)
    import threading; i._order_lock = threading.RLock()
    i._on_order_event(object(), _generation=1)
    assert called == []
    i._on_order_event(object(), _generation=2)
    assert len(called) == 1
