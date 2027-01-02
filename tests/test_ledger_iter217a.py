"""iter217 A路审计缺陷行为回归测试。

每项:复现输入 -> 修复后预期 + 合法输入不误杀。
1 最新指标按timestamp取组内第一行;2 未来门统一(校验器+基准);
3 合规报告流式聚合;4 策略参数写入上限;5 情景数值域;
6 query截断标记按实际总数;7 熔断窗口封顶;8 QualityReport校验。
"""
import inspect
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# ---------- 1+5 风险监控:最新指标排序 / 情景数值域 ----------
def _risk_monitor(tmp_path):
    from core.risk_monitoring.enhanced_risk_monitor import (
        EnhancedRiskMonitor)
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    mon = EnhancedRiskMonitor({'db_path': str(tmp_path / 'risk.sqlite')})
    db = UnifiedSQLiteAccess.get_instance(str(mon.db_path))
    return mon, db


def test_latest_metrics_by_timestamp_not_rowid(tmp_path):
    mon, db = _risk_monitor(tmp_path)
    now = datetime.now()
    rows = [
        # 当前指标先落库,延迟补录的旧指标后落库(rowid更大)
        ('var', 9.0, 'high', now - timedelta(minutes=5)),
        ('var', 1.0, 'low', now - timedelta(minutes=50)),
        # 同timestamp并列:rowid大者胜
        ('tie', 7.0, 'medium', now - timedelta(minutes=1)),
        ('tie', 8.0, 'medium', now - timedelta(minutes=1)),
    ]
    with db.get_connection() as conn:
        for name, value, level, ts in rows:
            conn.execute(
                'INSERT INTO risk_metrics (name, value, threshold, level,'
                ' category, timestamp, confidence, trend, prediction)'
                ' VALUES (?, ?, 1, ?, ?, ?, 0.5, ?, NULL)',
                (name, value, level, 'market', ts.isoformat(), 'stable'))
        conn.commit()
    latest = mon.get_latest_risk_metrics()
    assert latest == {'var': 9.0, 'tie': 8.0}  # 补录旧行不冒充当前
    assert mon.last_latest_metrics_assessed is True
    status = mon.get_current_risk_status()
    assert status['assessed'] is True
    assert status['total_metrics'] == 2
    assert status['risk_distribution'] == {'high': 1, 'medium': 1}
    assert status['last_update'] >= (now - timedelta(minutes=1)).isoformat()


def test_risk_scenarios_invalid_domain_not_fresh(tmp_path):
    mon, db = _risk_monitor(tmp_path)
    now = datetime.now().isoformat()
    rows = [
        ('ok', 0.5, 2.0, 1.0),
        ('bad_domain', 2.0, -5.0, -1.0),   # 概率>1/impact负/分数负
        ('bad_type', 0.5, 'abc', 5.0),     # 非数值
        ('edge', 1.0, 0.0, 0.0),           # 边界合法不误杀
    ]
    with db.get_connection() as conn:
        for name, prob, impact, score in rows:
            conn.execute(
                'INSERT INTO risk_scenarios (name, description, probability,'
                ' impact, risk_score, affected_metrics,'
                ' mitigation_strategies, timestamp)'
                " VALUES (?, 'd', ?, ?, ?, 'm', 'x', ?)",
                (name, prob, impact, score, now))
        conn.commit()
    by_name = {s['name']: s for s in mon.get_risk_scenarios(limit=10)}
    assert by_name['ok']['fresh'] is True
    assert by_name['ok']['degraded'] is False
    assert by_name['ok']['invalid_fields'] == []
    assert by_name['edge']['fresh'] is True
    bad = by_name['bad_domain']
    assert bad['fresh'] is False and bad['stale'] is True
    assert bad['degraded'] is True
    assert set(bad['invalid_fields']) == {
        'probability', 'impact', 'risk_score'}
    assert bad['probability'] == 2.0  # 原值披露,不编造修正
    assert by_name['bad_type']['degraded'] is True
    assert by_name['bad_type']['invalid_fields'] == ['impact']
    assert by_name['bad_type']['fresh'] is False


# ---------- 2 未来门:回测校验器 ----------
def _validator_df(end, periods=300, freq='D'):
    dates = pd.date_range(end=end, periods=periods, freq=freq)
    close = 10 + np.sin(np.arange(periods) / 10.0)
    return pd.DataFrame({
        'date': dates, 'open': close, 'high': close + 0.5,
        'low': close - 0.5, 'close': close, 'volume': 1000,
        'signal': [0, 1] * (periods // 2), 'code': '600000.SH'})


def test_validator_future_bar_not_excellent():
    from backtest.backtest_validator import (
        BacktestDataQuality, ProfessionalBacktestValidator)
    v = ProfessionalBacktestValidator()
    today = pd.Timestamp.now().normalize()
    # 合法历史/今日日线不误杀,仍可 excellent
    for end in (today - pd.Timedelta(days=1), today):
        r = v.validate_backtest_data(
            _validator_df(end), stock_code='600000.SH')
        assert r.is_valid is True
        assert r.quality_level is BacktestDataQuality.EXCELLENT
    # 未来1天日线(日期>今日)不再容忍
    r = v.validate_backtest_data(
        _validator_df(today + pd.Timedelta(days=1)),
        stock_code='600000.SH')
    assert r.is_valid is False
    assert r.quality_level is not BacktestDataQuality.EXCELLENT
    assert any('未来' in e for e in r.errors)
    # 未来12小时日内 bar 同样拒绝(超当前+5分钟)
    r = v.validate_backtest_data(
        _validator_df(pd.Timestamp.now() + pd.Timedelta(hours=12),
                      periods=300, freq='h'),
        stock_code='600000.SH')
    assert r.is_valid is False
    assert any('未来' in e for e in r.errors)


def test_validator_results_future_trade_and_axis():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    n = 40
    dates = pd.date_range(
        end=pd.Timestamp.now().normalize() - pd.Timedelta(days=1),
        periods=n, freq='D')
    equity = np.linspace(100, 110, n) + np.sin(np.arange(n)) * 0.5
    results = pd.DataFrame({'date': dates, 'equity': equity,
                            'symbol': '600000.SH'})
    trades = [{'price': 10.0, 'quantity': 100,
               'timestamp': str(dates[i].date()),
               'side': 'buy' if i % 2 == 0 else 'sell',
               'symbol': '600000.SH', 'order_id': f'o{i}'}
              for i in range(12)]
    legit = v.validate_backtest_results(results, trades)
    assert not any('未来' in e or '坏价量' in e for e in legit.errors)
    # 未来12小时成交计坏记录
    bad_trades = [dict(t) for t in trades]
    bad_trades[0]['timestamp'] = (
        datetime.now() + timedelta(hours=12)).isoformat()
    r = v.validate_backtest_results(results, bad_trades)
    assert r.is_valid is False
    assert any('坏价量' in e for e in r.errors)
    assert r.quality_score < legit.quality_score
    # 结果时间轴含明日日期报未来
    bad_results = results.copy()
    bad_results.loc[bad_results.index[-1], 'date'] = (
        pd.Timestamp.now().normalize() + pd.Timedelta(days=1))
    r = v.validate_backtest_results(bad_results, trades)
    assert r.is_valid is False
    assert any('未来' in e for e in r.errors)


# ---------- 2 未来门:TWAP/VWAP 基准剔除未来 bar 降覆盖 ----------
def _bench_df(times, prices):
    return pd.DataFrame({
        'datetime': times, 'open': prices, 'high': prices, 'low': prices,
        'close': prices, 'volume': [100] * len(times),
        'symbol': ['600000.SH'] * len(times)})


def test_benchmarks_future_bar_excluded_coverage_drops():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    now = datetime.now().replace(microsecond=0)
    times = [now - timedelta(minutes=m) for m in (50, 40, 30, 20, 10)]
    times.append(now + timedelta(minutes=30))  # 未来bar,价格100污染源
    df = _bench_df(times, [10.0] * 5 + [100.0])
    start, end = now - timedelta(minutes=60), now + timedelta(minutes=30)
    twap = b.calculate_twap(df, start, end, expected_bars=6)
    assert twap == pytest.approx(10.0)  # 未来bar不进计算
    assert b.last_twap_coverage < 1.0
    assert 'future_bars_excluded:1' in b.last_twap_degraded
    assert 'future_window' in b.last_twap_degraded
    vwap = b.calculate_vwap(df, start, end, expected_bars=6)
    assert vwap == pytest.approx(10.0)
    assert b.last_vwap_coverage < 1.0
    assert b.last_vwap_bar_coverage < 1.0
    assert 'future_bars_excluded:1' in b.last_vwap_degraded


def test_benchmarks_historical_and_tolerance_not_killed():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    b = ExecutionBenchmarks()
    now = datetime.now().replace(microsecond=0)
    # 历史窗口满覆盖无 degraded
    times = [now - timedelta(days=2, minutes=m) for m in (20, 10, 0)]
    df = _bench_df(times, [10.0, 10.0, 10.0])
    assert b.calculate_twap(
        df, times[0], times[-1], expected_bars=3) == pytest.approx(10.0)
    assert b.last_twap_coverage == pytest.approx(1.0)
    assert not b.last_twap_degraded
    assert b.calculate_vwap(
        df, times[0], times[-1], expected_bars=3) == pytest.approx(10.0)
    assert b.last_vwap_coverage == pytest.approx(1.0)
    assert b.last_vwap_bar_coverage == pytest.approx(1.0)
    # 5分钟时钟偏差内 bar 合法
    times = [now - timedelta(minutes=20), now - timedelta(minutes=10),
             now + timedelta(minutes=2)]
    df = _bench_df(times, [10.0, 10.0, 10.0])
    assert b.calculate_twap(
        df, times[0], times[-1], expected_bars=3) == pytest.approx(10.0)
    assert not b.last_twap_degraded
    # 今日日线合法;明日日线剔除降级
    today = now.replace(hour=0, minute=0, second=0)
    times = [today - timedelta(days=2), today - timedelta(days=1), today]
    df = _bench_df(times, [10.0, 10.0, 10.0])
    assert b.calculate_twap(
        df, times[0], today, expected_bars=3) == pytest.approx(10.0)
    assert b.last_twap_coverage == pytest.approx(1.0)
    times = [today - timedelta(days=2), today - timedelta(days=1),
             today + timedelta(days=1)]
    df = _bench_df(times, [10.0, 10.0, 100.0])
    out = b.calculate_twap(
        df, times[0], times[-1], expected_bars=3)
    assert out is None or out == pytest.approx(10.0)
    assert b.last_twap_coverage < 1.0
    assert 'future_bars_excluded:1' in b.last_twap_degraded


# ---------- 3+6 合规:流式报告 / 截断标记 ----------
def _compliance_logger(tmp_path, name='audit.db'):
    from core.risk.compliance_audit_logger import ComplianceAuditLogger
    return ComplianceAuditLogger(db_path=str(tmp_path / name))


def _insert_audit(lg, rows):
    with lg._get_connection() as conn:
        conn.executemany(
            'INSERT INTO audit_records (event_id, timestamp, event_type,'
            ' user_id, plugin_id, success) VALUES (?, ?, ?, ?, ?, ?)', rows)
        conn.commit()


def test_compliance_report_streaming_aggregation(tmp_path):
    lg = _compliance_logger(tmp_path)
    try:
        now = datetime.now(timezone.utc)
        ts = now.isoformat()
        _insert_audit(lg, [
            ('e1', ts, 'user_login', 'u1', 'p1', 1),
            ('e2', ts, 'data_access', 'u1', 'p2', 0),
            ('e3', ts, 'data_access', 'u2', '', 2),      # unknown success
            ('e4', ts, 'user_login', 'u2', 'p1', 1),
            ('e5', (now - timedelta(days=10)).isoformat(),
             'user_login', 'u9', 'p9', 1),               # 窗口外
        ] + [(f'bulk{i}', ts, 'data_access', 'u1', 'p1', 1)
             for i in range(3000)])
        with lg._get_connection() as conn:
            conn.executemany(
                'INSERT INTO compliance_flags (event_id, regulation,'
                ' requirement, compliance_level, mandatory, description)'
                ' VALUES (?, ?, ?, ?, ?, ?)',
                [('e1', 'SOX', 'r', 'compliant', 1, 'd'),
                 ('e1', 'SOX', 'r', 'partial', 1, 'd'),
                 ('e4', 'GDPR', 'r', 'compliant', 1, 'd'),
                 ('e5', 'SOX', 'r', 'compliant', 1, 'd')])  # 窗口外不计
            conn.commit()
        rep = lg.generate_compliance_report(
            datetime.now() - timedelta(days=1),
            datetime.now() + timedelta(days=1))
        stats = rep['basic_statistics']
        assert stats['total_events'] == 3004
        assert stats['successful_events'] == 3002
        assert stats['failed_events'] == 1
        assert stats['unknown_success_events'] == 1
        assert stats['unique_users'] == 2
        assert stats['unique_plugins'] == 2
        assert rep['event_type_statistics'] == {
            'user_login': 2, 'data_access': 3002}
        assert rep['compliance_statistics'] == {
            'SOX': {'compliant': 1, 'partial': 1},
            'GDPR': {'compliant': 1}}
        assert 'unknown_success_value' in rep['degraded_reasons']
        rep_sox = lg.generate_compliance_report(
            datetime.now() - timedelta(days=1),
            datetime.now() + timedelta(days=1), regulation='SOX')
        assert rep_sox['compliance_statistics'] == {
            'SOX': {'compliant': 1, 'partial': 1}}
        # 流式聚合回归:不物化全窗口明细/ID集合
        src = inspect.getsource(lg.generate_compliance_report)
        assert '_rows' not in src and '_in_ids' not in src
    finally:
        lg.close()


def test_query_records_truncated_by_actual_total(tmp_path):
    lg = _compliance_logger(tmp_path, 'q.db')
    try:
        now = datetime.now(timezone.utc)
        _insert_audit(lg, [
            (f'e{i}', (now - timedelta(seconds=i)).isoformat(),
             'user_login', 'u1', 'p1', 1) for i in range(1005)
        ] + [('special', now.isoformat(), 'user_login', 'only', 'p1', 1)])
        # limit=2000 但实际1条:不报截断
        recs = lg.query_records(user_id='only', limit=2000)
        assert len(recs) == 1
        assert lg.last_query_truncated is False
        # 实际总数>封顶返回数:报截断
        recs = lg.query_records(limit=2000)
        assert len(recs) == 1000
        assert lg.last_query_truncated is True
        recs = lg.query_records(limit=10)
        assert len(recs) == 10
        assert lg.last_query_truncated is True
        # 坏JSON跳过少返回:总数>返回数同样披露截断+degraded
        with lg._get_connection() as conn:
            conn.execute(
                'INSERT INTO audit_records (event_id, timestamp,'
                ' event_type, user_id, success, context)'
                ' VALUES (?, ?, ?, ?, ?, ?)',
                ('badjson', now.isoformat(), 'user_login', 'bad', 1,
                 '{not json'))
            conn.commit()
        recs = lg.query_records(user_id='bad', limit=2000)
        assert recs == []
        assert lg.last_query_truncated is True
        assert lg.last_query_degraded is True
    finally:
        lg.close()


# ---------- 4 策略参数写入上限 ----------
def _strategy_db(tmp_path):
    from core.strategy.strategy_database import StrategyDatabaseManager
    from loguru import logger as _lg
    db = StrategyDatabaseManager.__new__(StrategyDatabaseManager)
    db.logger = _lg
    db.validator = SimpleNamespace(
        validate_strategy_data=lambda d: bool(d.get('name')))
    conn = sqlite3.connect(str(tmp_path / 's.db'))
    conn.row_factory = sqlite3.Row
    db._get_connection = lambda: conn
    db._init_database()
    return db


def _fake_strategy_class():
    from core.strategy.base_strategy import BaseStrategy

    class FakeStrategy(BaseStrategy):
        def _init_default_parameters(self):
            pass

        def generate_signals(self, data):
            return []
    return FakeStrategy


def test_strategy_parameter_write_limits(tmp_path):
    from core.strategy.base_strategy import StrategyParameter
    db = _strategy_db(tmp_path)
    cls = _fake_strategy_class()
    # 合法注册+保存不误杀
    db.register_strategy(cls, {'name': 'S1', 'parameters': {
        'period': {'value': 20, 'type': 'int'}}})
    assert len(db.get_strategy_info('S1')['parameters']) == 1
    db.save_strategy_parameters('S1', {
        'period': StrategyParameter('period', 30, int)})
    assert db.get_strategy_info(
        'S1')['parameters']['period']['value'] == 30
    # 注册超10000整批拒绝:旧参数保留,新策略不落盘
    big = {f'p{i}': i for i in range(10001)}
    with pytest.raises(ValueError):
        db.register_strategy(cls, {'name': 'S1', 'parameters': big})
    assert db.get_strategy_info(
        'S1')['parameters']['period']['value'] == 30
    with pytest.raises(ValueError):
        db.register_strategy(cls, {'name': 'S_big', 'parameters':
                                  {f'p{i}': i for i in range(20000)}})
    assert db.get_strategy_info('S_big') is None
    # 保存超限整批拒绝不删旧参数
    with pytest.raises(ValueError):
        db.save_strategy_parameters('S1', big)
    assert db.get_strategy_info(
        'S1')['parameters']['period']['value'] == 30
    # 边界10000合法,读回不截断
    db.register_strategy(cls, {'name': 'S_cap', 'parameters': {
        f'p{i}': i for i in range(10000)}})
    info = db.get_strategy_info('S_cap')
    assert len(info['parameters']) == 10000
    assert info['parameters_truncated'] is False


def test_strategy_import_parameter_limits(tmp_path):
    db = _strategy_db(tmp_path)
    # 单策略超限:该条失败不落盘,合法条照常导入
    data = [
        {'name': 'Imp_ok', 'class_path': 'strategies.x.Y',
         'is_active': True, 'parameters': {'period': 20}},
        {'name': 'Imp_big', 'class_path': 'strategies.x.Y',
         'is_active': True,
         'parameters': {f'p{i}': i for i in range(10001)}},
    ]
    assert db.import_strategies(data) == (1, 1)
    assert db.get_strategy_info('Imp_ok') is not None
    assert 'Imp_big' not in {
        s['name'] for s in db.export_strategies()}
    # 导入总量超100000:整批拒绝不落盘
    shared = {f'p{i}': i for i in range(10000)}
    bulk = [{'name': f'Bulk{i}', 'class_path': 'strategies.x.Y',
             'parameters': shared} for i in range(11)]
    assert db.import_strategies(bulk) == (0, 11)
    assert db.last_import_error
    assert 'Bulk0' not in {s['name'] for s in db.export_strategies()}


# ---------- 7 熔断窗口封顶 ----------
def test_circuit_breaker_window_max_calls_capped():
    from core.risk.enhanced_circuit_breaker import (
        CircuitBreakerConfig, EnhancedCircuitBreaker)
    for bad in (10001, 1000000):
        with pytest.raises(ValueError):
            CircuitBreakerConfig(window_max_calls=bad)
    # 构造后篡改配置,熔断器构造期复核拒绝
    cfg = CircuitBreakerConfig(window_max_calls=10)
    cfg.window_max_calls = 10001
    with pytest.raises(ValueError):
        EnhancedCircuitBreaker('t217_bad', cfg)
    # 边界10000与0(禁用计数窗口)合法
    cb = EnhancedCircuitBreaker(
        't217_cap', CircuitBreakerConfig(window_max_calls=10000))
    assert cb._recent_results.maxlen == 10000
    cb = EnhancedCircuitBreaker(
        't217_off', CircuitBreakerConfig(window_max_calls=0))
    assert cb._recent_results.maxlen == 1000


# ---------- 8 QualityReport 构造校验 ----------
def test_quality_report_validation():
    from core.risk.data_quality_monitor import QualityLevel, QualityReport
    base = dict(metrics={}, issues=[], recommendations=[], data_info={})
    # NaN/Inf/越界/bool/字符串分数拒绝
    for score in (float('nan'), float('inf'), -0.1, 1.01, True, '0.9'):
        with pytest.raises(ValueError):
            QualityReport(overall_score=score,
                          quality_level=QualityLevel.EXCELLENT, **base)
    # 等级优于分数应得等级拒绝(夸大)
    with pytest.raises(ValueError):
        QualityReport(overall_score=0.2,
                      quality_level=QualityLevel.EXCELLENT, **base)
    with pytest.raises(ValueError):
        QualityReport(overall_score=0.94,
                      quality_level=QualityLevel.EXCELLENT, **base)
    # 阈值边界与保守降级合法不误杀(0.95分降为GOOD)
    assert QualityReport(overall_score=0.95,
                         quality_level=QualityLevel.EXCELLENT,
                         **base).quality_level is QualityLevel.EXCELLENT
    assert QualityReport(overall_score=0.95,
                         quality_level=QualityLevel.GOOD,
                         **base).quality_level is QualityLevel.GOOD
    assert QualityReport(overall_score=0.0,
                         quality_level=QualityLevel.CRITICAL,
                         **base).overall_score == 0.0
    # 字符串等级归一
    assert QualityReport(overall_score=0.9, quality_level='good',
                         **base).quality_level is QualityLevel.GOOD
    # metrics 非有限/非数值拒绝,None=未评估合法
    with pytest.raises(ValueError):
        QualityReport(overall_score=0.9, quality_level=QualityLevel.GOOD,
                      metrics={'a': float('nan')}, issues=[],
                      recommendations=[], data_info={})
    with pytest.raises(ValueError):
        QualityReport(overall_score=0.9, quality_level=QualityLevel.GOOD,
                      metrics={'a': 'x'}, issues=[],
                      recommendations=[], data_info={})
    rep = QualityReport(overall_score=0.9,
                        quality_level=QualityLevel.GOOD,
                        metrics={'a': None, 'b': 0.5}, issues=[],
                        recommendations=[], data_info={})
    assert rep.metrics == {'a': None, 'b': 0.5}


def test_quality_report_defensive_copy_and_monitor_integration():
    from core.risk.data_quality_monitor import (
        DataQualityMonitor, QualityIssue, QualityLevel, QualityMetric,
        QualityReport)
    metrics = {'completeness': 0.9}
    issue = QualityIssue(QualityMetric.VALIDITY, 'low', 'desc',
                         0.9, 0.5, 'fix')
    issues = [issue]
    recs = ['r1']
    info = {'nested': {'x': 1}}
    rep = QualityReport(overall_score=0.9,
                        quality_level=QualityLevel.GOOD,
                        metrics=metrics, issues=issues,
                        recommendations=recs, data_info=info)
    metrics['completeness'] = 0.0
    issue.description = 'mutated'
    issues.append(QualityIssue(QualityMetric.VALIDITY, 'low', 'new',
                               0.1, 0.5, 'fix'))
    recs.append('r2')
    info['nested']['x'] = 99
    assert rep.metrics['completeness'] == 0.9
    assert len(rep.issues) == 1
    assert rep.issues[0].description == 'desc'
    assert rep.recommendations == ['r1']
    assert rep.data_info['nested']['x'] == 1
    # 监控器合法评估路径不被新校验误杀
    df = pd.DataFrame({
        'open': [10.0] * 30, 'high': [11.0] * 30, 'low': [9.0] * 30,
        'close': [10.0] * 30, 'volume': [1000] * 30,
        'timestamp': pd.date_range(end=pd.Timestamp.now(), periods=30)})
    report = DataQualityMonitor().evaluate_data_quality(df, 'kline')
    assert 0 <= report.overall_score <= 1
    assert isinstance(report.quality_level, QualityLevel)
