# 迭代92回归: AI回测/风控覆盖、NaN钳制、字符串false、活引用、并发隔离
import math
import threading

import pandas as pd
import pytest


def _risk_svc(rows_by_call):
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = object()
    calls = iter(rows_by_call)
    svc._rows = lambda q, p: next(calls)
    return svc


def test_volume_anomaly_missing_coverage_not_assessed():
    svc = _risk_svc([[('000001', 100.0, 10.0)], [(100.0,)]])
    r = svc._detect_volume_anomalies(['000001', '000002'])
    assert r['detected'] is None and r['assessed'] is False
    assert r['coverage'] == 0.5


def test_volume_anomaly_nan_std_not_assessed():
    svc = _risk_svc([[('000001', 100.0, float('nan'))]])
    r = svc._detect_volume_anomalies(['000001'])
    assert r['detected'] is None and r['assessed'] is False


def test_price_anomaly_short_history_not_assessed():
    rows = [('000001', f'2026-01-{i+1:02d}', 10.0 + i * 0.01, 10.0)
            for i in range(5)]
    svc = _risk_svc([rows])
    r = svc._detect_price_anomalies(['000001'])
    assert r['detected'] is None and r['assessed'] is False
    assert r['coverage'] == 0.0


def test_price_anomaly_nan_close_not_counted():
    rows = [('000001', f'2026-01-{i+1:02d}', float('nan'), 10.0)
            for i in range(15)]
    svc = _risk_svc([rows])
    r = svc._detect_price_anomalies(['000001'])
    assert r['detected'] is None and r['assessed'] is False


def test_backtest_config_dates_and_monthly_compounding():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestConfig, AISelectionBacktestService)
    cfg = AISelectionBacktestConfig(start_date='2026-01-01',
                                    end_date='2026-02-01')
    assert cfg.start_date == '2026-01-01' and cfg.end_date == '2026-02-01'
    df = pd.DataFrame({'returns': [0.10, -0.10, 0.05]},
                      index=pd.to_datetime(
                          ['2026-01-05', '2026-01-20', '2026-02-03']))
    m = AISelectionBacktestService._monthly_returns(df)
    assert m[0]['month'] == '2026-01'
    assert m[0]['return'] == pytest.approx(-0.01)  # 复利非相加
    assert m[1]['return'] == pytest.approx(0.05)


def test_universe_metadata_thread_isolated():
    from core.services.ai_selection_backtest_service import (
        AISelectionBacktestService)
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    svc._tls = threading.local()
    svc._last_universe_metadata = {'who': 'main'}
    seen = {}

    def worker():
        seen['before'] = svc._last_universe_metadata
        svc._last_universe_metadata = {'who': 'worker'}
        seen['after'] = svc._last_universe_metadata

    t = threading.Thread(target=worker)
    t.start(); t.join()
    assert seen['before'] is None
    assert seen['after'] == {'who': 'worker'}
    assert svc._last_universe_metadata == {'who': 'main'}


def test_sentiment_get_config_string_false_not_enabled():
    from plugins.sentiment_data_sources.config_base import ConfigurablePlugin

    class P(ConfigurablePlugin):
        def get_config_schema(self):
            return []

        def get_default_config(self):
            return {}

        def validate_config(self, config):
            return True, ''

    p = P()
    p._config = {'enable_trend_analysis': 'false',
                 'use_free_tier': 'true', 'name': 'x'}
    assert p.get_config('enable_trend_analysis', True) is False
    assert p.get_config('use_free_tier', True) is True
    assert p.get_config('missing_flag', True) is True
    assert p.get_config('name', 'd') == 'x'


def test_anomaly_ids_unique_same_second():
    from core.ai.data_anomaly_detector import (
        AnomalyDetectionConfig, DataAnomalyDetector)
    det = DataAnomalyDetector.__new__(DataAnomalyDetector)
    det.config = AnomalyDetectionConfig()
    det.last_partial_errors = []
    df = pd.DataFrame({'a': [None] * 10, 'b': [None] * 10})
    out1 = det._detect_missing_data(df, 'src', '000001', 'daily')
    out2 = det._detect_missing_data(df, 'src', '000001', 'daily')
    ids = [a.anomaly_id for a in out1 + out2]
    assert len(ids) == 4 and len(set(ids)) == 4  # 同秒同型不互相覆盖


def test_fusion_history_copy_not_live():
    from core.ai.intelligent_selection.fusion_engine import PredictionFusionEngine as FusionEngine
    eng = FusionEngine.__new__(FusionEngine)
    eng.fusion_history = [{'score': 0.5}]
    hist = eng.get_fusion_history()
    hist[0]['score'] = 9.9
    assert eng.fusion_history[0]['score'] == 0.5


def test_advanced_risk_nan_train_score_not_full_confidence():
    import asyncio
    from types import SimpleNamespace
    from core.services.advanced_risk_control_service import (
        AdvancedRiskControlService)
    svc = AdvancedRiskControlService.__new__(AdvancedRiskControlService)
    svc.ml_models = {'risk_prediction': SimpleNamespace(
        predict=lambda X: [0.5], feature_importances_=[0.1] * 9)}
    svc.scalers = {'risk_features': SimpleNamespace(
        transform=lambda X: X)}
    svc.model_performance = {'risk_prediction': {'test_score': float('nan')}}
    _adv = SimpleNamespace(drawdown_risk=0.1, correlation_breakdown=0.1,
                           liquidity_at_risk=0.1, herding_risk=0.1,
                           sentiment_risk=0.1)
    svc.risk_data_history = [{'basic_risk_metrics': {},
                              'advanced_risk_metrics': _adv}] * 20
    pred = asyncio.run(svc.predict_risk_level())
    assert pred is not None and pred.confidence == 0.0  # NaN不钳满格


def test_strict_bool_sites_no_string_false_enable():
    # 行为级: strict_bool 本身 + 关键站点已接线(源码核对,GUI/插件不真跑)
    from core.bool_parsing import strict_bool
    assert strict_bool('false', default=True) is False
    assert strict_bool('false') is False
    assert strict_bool(None, default=True) is True
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ['core/services/bettafish_advanced_monitoring_service.py',
                'core/services/asset_fallback_loader.py',
                'plugins/data_sources/stock/tongdaxin_plugin.py',
                'core/services/ai_prediction_service.py',
                'core/services/llm_config_service.py']:
        assert 'strict_bool' in (root / rel).read_text(), rel


def test_integration_fake_zero_fields_none():
    import asyncio
    from dataclasses import dataclass, field
    from types import SimpleNamespace
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService)
    svc = AISelectionIntegrationService.__new__(AISelectionIntegrationService)
    saved = {}
    svc._database_service = SimpleNamespace(
        save_ai_selection_results=lambda rows: saved.update(rows=rows) or True)
    @dataclass
    class _Crit:
        risk_level: object = None
    result = SimpleNamespace(
        selected_stocks=['000001'], criteria=_Crit(), result_id='r1',
        strategy_id='s1', selection_date=None, overall_explanation='x',
        stock_scores={}, weights={})
    asyncio.run(svc._save_selection_result(result))
    row = saved['rows'][0]
    assert row['confidence'] is None and row['expected_return'] is None
    assert row['score'] is None  # 缺失不写假0
