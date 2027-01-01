"""迭代144 回归:审计假成功/信号方向/错票身份/插件市场导入/质量缺列。"""
import math
import pandas as pd
import pytest


def test_risk_subscriber_strict_bool_imported():
    import core.risk.risk_event_subscribers as m
    assert m.strict_bool('false') is False


def test_audit_record_bool_fields_and_dedup(tmp_path):
    from core.risk.compliance_audit_logger import AuditRecord, ComplianceAuditLogger, EventType
    from datetime import datetime
    r = AuditRecord(event_id='E1', timestamp=datetime.now(), event_type=EventType.ERROR_OCCURRED,
                    sensitive_data_accessed='false', requires_approval='false')
    assert r.sensitive_data_accessed is False and r.requires_approval is False
    log = ComplianceAuditLogger(db_path=str(tmp_path / 'a.db'))
    assert log._log_record(r) == 'E1'
    r2 = AuditRecord(event_id='E1', timestamp=datetime.now(), event_type=EventType.ERROR_OCCURRED,
                     operation='different')
    with pytest.raises(RuntimeError):
        log._log_record(r2)


def test_builtin_sell_passes_bridge_direction():
    # SELL平多信号止损/止盈为None可过桥(原开空方向被拒)
    from core.trading.signal_adapters import SignalToOrderConverter
    from analysis.pattern_base import SignalType
    from datetime import datetime
    class Sig:
        signal_type = SignalType.SELL; position_size = 100; price = 10.0
        confidence = 0.8; stop_loss = None; take_profit = None
        strategy_name = 't'; timestamp = datetime.now()
        stock_code = '600000'; account_id = 'A1'
        metadata = {'stock_code': '600000', 'account_id': 'A1'}
    _o=SignalToOrderConverter.convert(Sig()); assert _o.stock_code=='600000' and _o.order_quantity==100 and _o.account_id=='A1'


def test_signal_identity_conflict_rejected():
    from core.trading.signal_adapters import SignalToOrderConverter
    from analysis.pattern_base import SignalType
    from datetime import datetime

    class Sig:
        signal_type = SignalType.BUY; position_size = 100; price = 10.0
        confidence = 0.8; stop_loss = 9.0; take_profit = 11.0
        strategy_name = 't'; timestamp = datetime.now()
        stock_code = '000001'; account_id = 'A2'
        metadata = {'stock_code': '600000', 'account_id': 'A1'}
    assert SignalToOrderConverter.convert(Sig()) is None
    Sig.metadata = {'stock_code': True, 'account_id': True}
    Sig.stock_code = None; Sig.account_id = None
    assert SignalToOrderConverter.convert(Sig()) is None


def test_plugin_market_importable():
    import plugins.plugin_market as m
    assert hasattr(m, 'PluginMarket')


def test_enhanced_quality_missing_cols_not_full():
    from core.services.enhanced_data_quality_monitor import EnhancedDataQualityMonitor
    m = EnhancedDataQualityMonitor.__new__(EnhancedDataQualityMonitor)
    assert m._calculate_validity(pd.DataFrame({'volume': [1, 2]}), 'kline_data') is None
    assert m._calculate_validity(pd.DataFrame({'price': [1.0]}), 'stock_list') is None


def test_market_cap_inf_and_factory():
    from core.services.market_cap_calculator import (
        StockMarketCapCalculator, MarketCapCalculatorFactory, MarketCapResult)
    r = StockMarketCapCalculator().calculate(1e308, {'total_shares': 1e308})
    assert r.market_cap is None
    assert MarketCapResult().to_dict().get('assessed') is False
    f = MarketCapCalculatorFactory()
    assert type(f.get_calculator('not_stock')).__name__ == 'DefaultMarketCapCalculator'
    with pytest.raises(ValueError):
        f.register_calculator('stock', StockMarketCapCalculator())


def test_validator_numeric_date():
    from backtest.backtest_validator import ProfessionalBacktestValidator as BacktestValidator
    v = BacktestValidator.__new__(BacktestValidator)
    df = pd.DataFrame({'date': [20260101, 20260102, 20260103], 'close': [1, 2, 3]})
    errors, warnings = [], []
    score = v._validate_timeseries(df, errors, warnings)
    assert score == 100.0 and not errors


def test_load_config_cross_param_atomic(tmp_path):
    import json
    from core.strategy.builtin_strategies import MAStrategy
    s = MAStrategy()
    cfg = {'name': s.name, 'parameters': {
        k: {'value': v.value} for k, v in s.parameters.items()}}
    cfg['parameters']['short_period'] = {'value': 50}
    cfg['parameters']['long_period'] = {'value': 10}
    p = tmp_path / 'c.json'; p.write_text(json.dumps(cfg))
    assert s.load_config(p) is False
    assert s.get_parameter('short_period') == 5


def test_level2_dead_callback_no_revive():
    from plugins.data_sources.stock.level2_realtime_plugin import Level2RealtimePlugin
    p = Level2RealtimePlugin.__new__(Level2RealtimePlugin)
    p._running = False; p._connection_status = {'sina': False}
    p._quote_cache = {}; p._subscriptions = {'sina': ['600000']}; p._callbacks = {}
    p._handle_websocket_message('sina', {'symbol': '600000', 'price': 10})
    assert p._quote_cache == {}


def test_enhanced_models_ratios_zero_and_table_name():
    from core.data.enhanced_models import (
        FinancialStatement, calculate_financial_ratios, generate_table_name, validate_symbol)
    from decimal import Decimal
    import datetime
    f = FinancialStatement(symbol='600000', report_date=datetime.date(2026, 1, 1),
                           report_type='annual', net_profit=Decimal(0),
                           shareholders_equity=Decimal(100), roe=Decimal('0.99'))
    out = calculate_financial_ratios(f)
    assert out.roe == 0 and f.roe == Decimal('0.99')
    with pytest.raises(ValueError):
        generate_table_name('x;DROP TABLE y--', 'kline', 'D')
    assert validate_symbol('!!!', 'unknown') is False
