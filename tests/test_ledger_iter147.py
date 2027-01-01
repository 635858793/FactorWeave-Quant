# -*- coding: utf-8 -*-
"""迭代147: 未定义名死路径/analyze串号/存量夹具契约。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest


def test_smart_recommendation_construct_and_invalid_count():
    from core.services.smart_recommendation_engine import SmartRecommendationEngine
    eng = SmartRecommendationEngine()
    assert asyncio.run(eng.get_recommendations('u1', count=0)) == []
    assert eng.last_recommendation_status == 'invalid_count'
    assert asyncio.run(eng.get_recommendations('u1', count=True)) == []


def test_analysis_convert_rejects_wrong_identity_and_bad_rows():
    from core.services.analysis_service import AnalysisService
    svc = AnalysisService.__new__(AnalysisService)
    base = pd.DataFrame({
        'symbol': ['000001'] * 3,
        'date': ['2026-12-28', '2026-12-29', '2026-12-30'],
        'open': [10.0, 10.5, 11.0], 'high': [11.0, 11.5, 12.0],
        'low': [9.0, 9.5, 10.0], 'close': [10.5, 11.0, 11.5],
        'volume': [100, 100, 100]})
    assert len(svc._convert_kline_to_market_data('000001', base)) == 3
    wrong = base.copy(); wrong['symbol'] = '999999'
    assert svc._convert_kline_to_market_data('000001', wrong) == []
    future = base.copy(); future.loc[2, 'date'] = '2999-01-01'
    assert svc._convert_kline_to_market_data('000001', future) == []
    neg = base.copy(); neg.loc[1, 'close'] = -5.0
    assert svc._convert_kline_to_market_data('000001', neg) == []
    bad_hl = base.copy(); bad_hl.loc[0, 'high'] = 1.0
    assert svc._convert_kline_to_market_data('000001', bad_hl) == []


def test_template_health_check_not_false_negative():
    from plugins.templates.standard_data_source_plugin import (
        StandardDataSourcePlugin)
    _saved = StandardDataSourcePlugin.__abstractmethods__
    StandardDataSourcePlugin.__abstractmethods__ = frozenset()
    try:
        obj = object.__new__(StandardDataSourcePlugin)
    finally:
        StandardDataSourcePlugin.__abstractmethods__ = _saved
    obj._quality_stats = {'avg_quality_score': None}
    obj._stats = {'total_requests': 0, 'successful_requests': 0,
                  'avg_response_time': 0.0}
    obj.config = SimpleNamespace(min_data_quality_score=0.5, timeout=10)
    obj.is_connected = lambda: True
    result = obj._perform_health_check()
    assert '_conn' not in str(result.message)
    assert result.details.get('connection_status') is True


def test_trend_consensus_copy_and_min_agreement():
    from plugins.strategies.trend_following import TrendFollowingManager
    mgr = TrendFollowingManager.__new__(TrendFollowingManager)
    sig = SimpleNamespace(symbol='000001.SZ', timestamp='2026-12-30', signal_type='buy',
                          confidence=0.8, reason='orig')
    sig2 = SimpleNamespace(symbol='000001.SZ', timestamp='2026-12-30', signal_type='buy',
                           confidence=0.6, reason='orig2')
    mgr.generate_all_signals = lambda data: {'a': [sig], 'b': [sig2]}
    out = mgr.get_consensus_signals(pd.DataFrame(), min_agreement=2)
    assert len(out) == 1 and out[0] is not sig
    assert sig.confidence == 0.8 and sig.reason == 'orig'
    with pytest.raises(ValueError):
        mgr.get_consensus_signals(pd.DataFrame(), min_agreement=0)


def test_market_cap_nan_counts_small_cap():
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._get_market_risk_data = lambda stocks: [
        {'symbol': 'A', 'date': __import__('datetime').date.today().isoformat(), 'volatility': 0.0, 'beta': 1.0, 'market_cap': float('nan')}]
    risk = svc._assess_market_risk(['A'], MagicMock())
    assert risk == pytest.approx(1.0 / 3.0)


def test_anomaly_stats_total_counter_not_capped_len():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    det = DataAnomalyDetector.__new__(DataAnomalyDetector)
    det.anomaly_records = {}
    det.detection_statistics = {
        'detection_rates': [0.1] * 1000, 'processing_times': [1.0] * 1000,
        'repair_success_rates': [1.0] * 1000, 'false_positive_rates': []}
    det.last_detection_status = 'ok'; det.last_detection_error = None
    det._total_detections = 1500
    det._total_repairs = 1200
    stats = det.get_anomaly_statistics()
    assert stats['detection_performance']['total_detections'] == 1500
    assert stats['repair_performance']['total_repairs'] == 1200


def test_backfill_timeliness_unassessed_not_zero_cap():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mgr = DataQualityMonitor()
    dates = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=10)
    df = pd.DataFrame({
        'symbol': ['000001'] * 10, 'date': dates,
        'open': 10.0, 'high': 11.0, 'low': 9.0, 'close': 10.5,
        'volume': 1000})
    report = mgr.evaluate_data_quality(df, 'kline', {'backfill': True})
    assert report.overall_score > 0
    assert 'timeliness' not in report.metrics


def test_uniqueness_stock_code_panel_not_dup():
    from core.risk.data_quality_monitor import DataQualityMonitor
    mgr = DataQualityMonitor()
    dates = pd.bdate_range('2026-12-01', periods=10)
    df = pd.DataFrame({
        'stock_code': ['000001'] * 10 + ['600000'] * 10,
        'date': list(dates) * 2, 'close': 10.0})
    assert mgr._assess_uniqueness(df) == 1.0


def test_identity_columns_conflict_rejected():
    from core.strategy.base_strategy import BaseStrategy
    dates = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=25)
    df = pd.DataFrame({
        'code': '600000', 'symbol': '000001', 'date': dates,
        'open': 10.0, 'high': 11.0, 'low': 9.0, 'close': 10.5,
        'volume': 1000}).set_index('date')
    _saved = BaseStrategy.__abstractmethods__
    BaseStrategy.__abstractmethods__ = frozenset()
    try:
        strat = object.__new__(BaseStrategy)
    finally:
        BaseStrategy.__abstractmethods__ = _saved
    valid, errors = strat.validate_data(df)
    assert valid is False and any('conflict' in e for e in errors)
