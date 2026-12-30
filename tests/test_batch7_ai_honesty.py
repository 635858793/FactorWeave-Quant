"""批次7 G4: 假深度学习/基本面覆盖/NLP schema/舆情代理/UI评分/标签泄漏。"""
import numpy as np
import pandas as pd
import pytest


def _kdata(n=60):
    rng = np.random.default_rng(5)
    close = 10 * np.cumprod(1 + rng.normal(0, 0.01, n))
    return pd.DataFrame({'open': close, 'high': close * 1.01,
                         'low': close * 0.99, 'close': close,
                         'volume': rng.integers(1000, 5000, n)})


def test_rule_fallback_not_deep_learning():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    svc._models = {}
    svc._gpu_enabled = False
    svc.get_device_for_prediction = lambda: 'cpu'
    out = svc._predict_with_deep_learning(_kdata())
    assert out['model_type'] == 'rule_based'
    assert out['confidence'] is None and out['confidence_calibrated'] is False
    assert out['real_model_used'] is False and 'score' in out
    ens = svc._predict_with_ensemble_method(_kdata())
    assert ens['model_type'] == 'rule_ensemble' and ens['confidence'] is None


def test_patterns_formula_not_deep_learning():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    patterns = [{'confidence': 0.8, 'signal_type': 'bullish'}] * 3
    analysis = {'avg_confidence': 0.8, 'bullish_signals': 3,
                'bearish_signals': 0, 'total_patterns': 3}
    out = svc._predict_with_patterns_deep_learning(_kdata(), patterns, analysis)
    assert out['model_type'] == 'rule_based' and out['confidence'] is None


def _sel_service():
    from core.services.ai_selection_integration_service import (
        AISelectionIntegrationService)
    return AISelectionIntegrationService.__new__(AISelectionIntegrationService)


def test_value_strategy_no_fundamentals_fail_closed():
    from core.services.ai_selection_integration_service import StockSelectionCriteria
    svc = _sel_service()
    stock_data = {f'00000{i}': {'price_data': _kdata()} for i in range(5)}
    with pytest.raises(ValueError, match='覆盖不足'):
        svc._value_strategy(stock_data, StockSelectionCriteria())
    with pytest.raises(ValueError, match='覆盖不足'):
        svc._growth_strategy(stock_data, StockSelectionCriteria())
    with pytest.raises(ValueError, match='覆盖不足'):
        svc._quality_strategy(stock_data, StockSelectionCriteria())


def test_value_strategy_with_fundamentals_runs():
    from core.services.ai_selection_integration_service import StockSelectionCriteria
    svc = _sel_service()
    stock_data = {
        'A': {'price_data': _kdata(), 'fundamental_data':
              {'pe_ratio': 8.0, 'pb_ratio': 0.9, 'dividend_yield': 0.04}},
        'B': {'price_data': _kdata(), 'fundamental_data':
              {'pe_ratio': 60.0, 'pb_ratio': 5.0}},
        'C': {'price_data': _kdata()},  # 无基本面剔除
    }
    selected, scores = svc._value_strategy(stock_data, StockSelectionCriteria())
    assert 'C' not in selected and selected[0] == 'A'


def test_nlp_schema_and_weight_alias_and_filters():
    from core.services.ai_selection_integration_service import (
        SelectionStrategy, StockSelectionCriteria)
    svc = _sel_service()
    crit = svc._convert_parsed_to_criteria(
        {'pe_ratio_max': 20, 'roe_min': 0.1, 'roe_max': 0.3,
         'fundamental_indicators': {'PE比率': 0.2, '负债率': 0.1},
         'max_stocks': 10}, SelectionStrategy.QUANTITATIVE)
    assert crit.roe_max == 0.3
    assert crit.fundamental_indicators == {'PE估值': 0.2, '资产负债率': 0.1}
    with pytest.raises(ValueError):
        svc._convert_parsed_to_criteria(
            {'pe_ratio_min': 30, 'pe_ratio_max': 10},
            SelectionStrategy.QUANTITATIVE)
    with pytest.raises(ValueError):
        svc._convert_parsed_to_criteria(
            {'max_stocks': 99999}, SelectionStrategy.QUANTITATIVE)
    # PE 过滤真执行: 缺数据/超限不通过
    assert svc._passes_fundamental_filters(
        {'fundamental_data': {'pe_ratio': 15}}, crit) is False  # ROE缺失
    assert svc._passes_fundamental_filters(
        {'fundamental_data': {'pe_ratio': 15, 'roe': 0.2}}, crit) is True
    assert svc._passes_fundamental_filters(
        {'fundamental_data': {'pe_ratio': 25, 'roe': 0.2}}, crit) is False


def test_sentiment_price_proxy_single_source():
    from core.agents.sentiment_agent import SentimentAnalysisAgent
    agent = SentimentAnalysisAgent.__new__(SentimentAnalysisAgent)
    agent.data_sources = ['price_proxy']
    agent.has_real_data = False
    assert agent.enable_real_sources() is False
    conf = agent._calculate_confidence(
        {'sources': ['price_proxy'], 'raw_data': {}},
        {'trend_strength': 1.0})
    assert conf <= 0.5


def test_fusion_excludes_price_proxy_sentiment():
    from core.agents.fusion_engine import SignalFusionEngine
    eng = SignalFusionEngine.__new__(SignalFusionEngine)
    signals = eng._extract_agent_signals({
        'sentiment_analysis': {'sentiment_score': 0.9, 'confidence': 0.9,
                               'data_quality': 'price_proxy',
                               'has_real_data': False},
        'technical_analysis': {'signal_value': 0.1, 'confidence': 0.6},
    })
    assert all(s.agent_name != 'sentiment' for s in signals)


def test_ui_fundamental_not_momentum_relabel():
    import components.ai_stock_selection as m
    assert m._fmt_score(None) == 'N/A' and m._fmt_conf(None) == '未校准'
    src = open(m.__file__).read()
    assert 'fundamental_score = momentum_score' not in src
    assert 'total_score * 0.4' not in src


def test_selector_no_label_leakage():
    from core.ai.intelligent_selection.intelligent_selector import (
        IntelligentModelSelector, SelectionRequest)
    sel = IntelligentModelSelector.__new__(IntelligentModelSelector)
    close = np.arange(10.0, 30.0)
    req = SelectionRequest.__new__(SelectionRequest)
    req.kline_data = {'open': close, 'high': close, 'low': close,
                      'close': close, 'volume': np.ones_like(close)}
    req.market_data = {}
    X, y = sel._aligned_xy(req)
    # X[t] 的 close 列 = close[t], y[t] = close[t+1], 不同行
    assert len(X) == len(close) - 1
    assert not np.allclose(X[:, 3], y)
    assert np.allclose(y, close[1:])
