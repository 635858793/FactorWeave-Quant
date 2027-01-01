# iter192 行为回归:回执互核/strict_bool/total_balance/attrs降级/身份互核/模型毒化
import math
from datetime import datetime, timedelta

import pandas as pd
import pytest


def test_payload_ok_marker_gaps():
    from core.bool_parsing import receipt_ok
    for bad in ({'error_code': 'X'}, {'failed': True}, {'stale': True},
                {'reconciliation_required': True}, 'pending', [False], 2,
                {'success': True, 'error_code': 'X'}, {'success': True, 'status': 'failed'}):
        assert receipt_ok(bad, payload_ok=True) is False, bad
    assert receipt_ok({'rows': [1, 2]}, payload_ok=True) is True
    assert receipt_ok({'success': True, 'error_code': ''}, payload_ok=True) is True


def test_strict_bool_illegal_not_silent():
    from core.risk.compliance_audit_logger import AuditRecord, EventType
    r = AuditRecord(event_id='e1', timestamp=datetime.now(),
                    event_type=list(EventType)[0], user_id='u', success=True,
                    sensitive_data_accessed='banana', requires_approval='banana')
    assert r.sensitive_data_accessed is True and r.requires_approval is True
    from core.trading.trading_mode import ModeContext, TradingMode
    ctx = ModeContext(TradingMode.LIVE, {'enable_risk_control': 'banana'})
    assert ctx.config['enable_risk_control'] is True


def test_total_balance_no_double_frozen():
    from core.trading.account_models import Account, AccountStatus
    now = datetime.now()
    a = Account(account_id='a1', account_name='a', account_type='stock',
                status=AccountStatus.ACTIVE, balance=100000.0,
                available_balance=80000.0, frozen_balance=20000.0,
                market_value=0.0, total_assets=100000.0, profit_loss=0.0,
                profit_loss_ratio=0.0, create_time=now, update_time=now)
    assert a.total_balance == 100000.0


def test_benchmark_duplicate_conflict_and_attrs():
    from core.trading.execution_benchmarks import ExecutionBenchmarks
    idx = pd.date_range('2026-01-01 09:30', periods=20, freq='min')
    df = pd.DataFrame({'close': [10.0] * 20, 'volume': [100] * 20}, index=idx)
    conflict = pd.concat([df, pd.DataFrame({'close': [100.0], 'volume': [100]}, index=[idx[0]])])
    b = ExecutionBenchmarks()
    val = b.calculate_twap(conflict, idx[0], idx[-1])
    assert val is None or val < 11  # 冲突组剔除,不抬基准
    df2 = df.copy(); df2.attrs['degraded'] = 'partial_source'
    assert b.calculate_twap(df2, idx[0], idx[-1]) is None


def test_kline_identity_all_columns():
    from core.data.repository import _validate_kline_identity
    df = pd.DataFrame({'symbol': ['600000.SH'], 'ts_code': ['000001.SZ'],
                       'open': [10.0], 'high': [10.0], 'low': [10.0], 'close': [10.0]})
    assert _validate_kline_identity(df, '600000.SH', 'D') is False


def test_distributed_completed_degraded_ambiguous():
    from distributed_node.api.models import TaskResult
    for res in ({'x': 1, 'degraded': 2}, {'degraded': 'garbage'}, {'failed_count': '3'}):
        with pytest.raises(Exception):
            TaskResult(task_id='t', status='completed', result=res,
                       completed_at=datetime.now())


def test_fusion_is_real_ambiguous_and_score_cap():
    from core.ai.intelligent_selection.fusion_engine import (
        FusionConfig, ModelPrediction, WeightedAverageFusion)
    p = ModelPrediction(model_type='m', prediction_value=1.0, score=100.0,
                        timestamp=datetime.now(), metadata={'is_real': 'garbage'})
    out = WeightedAverageFusion(FusionConfig()).fuse_predictions([p])
    assert out.score <= 1 and 'm' not in (out.contributing_models or [])


def test_anomaly_all_disabled_not_ok():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    det = DataAnomalyDetector()
    for f in ('enable_missing_data_detection', 'enable_duplicate_detection',
              'enable_outlier_detection', 'enable_temporal_detection',
              'enable_pattern_detection'):
        if hasattr(det.config, f):
            setattr(det.config, f, False)
    df = pd.DataFrame({'close': [10.0, 1000.0, 10.0]})
    det.detect_anomalies(df, 'test', '600000.SH', 'kline')
    assert det.last_detection_status in ('disabled', 'no_data')


def test_panel_liquidation_missing_cash():
    import numpy as np
    from backtest.panel_engine import PanelResult
    r = PanelResult(equity=np.array([[100000.0], [110000.0]]),
                    positions=np.array([[0.0], [1000.0]]),
                    trade_count=np.array([0]), fees_paid=np.array([0.0]),
                    div_received=np.array([0.0]), codes=['600000.SH'],
                    cash_end=None, last_mark=None)
    liq = r.liquidation_equity()
    assert liq is None or all(math.isnan(x) for x in np.atleast_1d(liq))
    assert r.performance(100000.0).get('assessed') is False


def test_sentiment_response_nan_rejected():
    from plugins.sentiment_data_source_interface import SentimentResponse
    with pytest.raises(Exception):
        SentimentResponse(success=True, data=[], composite_score=float('nan'),
                          quality_score=100, error_message='boom',
                          update_time=datetime.now() + timedelta(days=365))
