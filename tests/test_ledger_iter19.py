"""台账迭代19: confidence常数簇尾巴清零回归。"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(rel):
    return open(os.path.join(ROOT, rel), encoding='utf-8').read()


def test_ai_prediction_tail_no_constant_confidence():
    src = _src('core/services/ai_prediction_service.py')
    tail = '\n'.join(src.split('\n')[3100:])
    tree = ast.parse(src)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if (isinstance(k, ast.Constant) and k.value == 'confidence'
                        and isinstance(v, ast.Constant)
                        and isinstance(v.value, (int, float))
                        and node.lineno > 3100):
                    bad.append(node.lineno)
    assert bad == [], f"尾巴常数confidence残留行: {bad}"
    assert "'reversal_probability'" not in tail


def test_ai_prediction_simple_execution_time_no_fabricated_confidence():
    from core.services.ai_prediction_service import AIPredictionService
    svc = AIPredictionService.__new__(AIPredictionService)
    r = svc._simple_execution_time_prediction({'record_count': 1000})
    assert r['confidence'] is None
    assert r['score'] is None
    assert r['confidence_calibrated'] is False
    assert r['predicted_time'] > 0


def test_builtin_early_return_zero_not_half():
    src = _src('core/strategy/builtin_strategies.py')
    assert 'return 0.5' not in src
    assert '最小置信度' not in src


def test_strategy_signal_calibrated_annotation():
    from datetime import datetime
    from core.strategy.base_strategy import StrategySignal, SignalType
    sig = StrategySignal(timestamp=datetime.now(), signal_type=SignalType.BUY,
                         price=10.0, confidence=0.7, strategy_name='t', reason='r')
    d = sig.to_dict()
    assert d['confidence_calibrated'] is False
    assert d['score'] == 0.7


def test_signal_to_order_metadata_carries_score():
    from datetime import datetime
    from core.strategy.base_strategy import StrategySignal, SignalType
    from core.trading.signal_adapters import SignalToOrderConverter
    sig = StrategySignal(timestamp=datetime.now(), signal_type=SignalType.BUY,
                         price=10.0, confidence=0.7, strategy_name='t', reason='r',
                         metadata={'stock_code': '000001'})
    order = SignalToOrderConverter.convert(sig, 't')
    assert order is not None
    assert order.metadata['score'] == 0.7
    assert order.metadata['confidence_calibrated'] is False


def test_pattern_tab_no_probability_key():
    src = _src('gui/widgets/analysis_tabs/pattern_tab_pro.py')
    assert "'probability'" not in src
    assert "'confidence': 0.5" not in src


def test_config_default_prediction_never_wins():
    from core.ai.config_recommendation_engine import (
        ConfigRecommendationEngine, OptimizationObjective)
    eng = ConfigRecommendationEngine.__new__(ConfigRecommendationEngine)
    cfgs = [{'id': 'default'}, {'id': 'real'}]
    perfs = [{'success_rate': 0.9, 'error_rate': 0.1, 'execution_time': 60.0,
              'throughput': 1000.0, 'is_default': True},
             {'success_rate': 0.5, 'error_rate': 0.5, 'execution_time': 120.0,
              'throughput': 10.0}]
    best, _ = eng._select_best_config(cfgs, perfs, OptimizationObjective.MAXIMIZE_SUCCESS_RATE)
    assert best['id'] == 'real'
    assert eng._calculate_confidence({}, perfs[0]) == 0.0


def test_sector_health_not_fabricated():
    src = _src('core/services/sector_fund_flow_service.py')
    assert "'health_score': 1.0" not in src
    assert 'return 0.5  # 默认中等健康度' not in src


def test_pattern_settle_no_fabricated_price():
    src = _src('analysis/pattern_manager.py')
    assert 'result_price = trigger_price' not in src


def test_pattern_evaluation_no_data_marked():
    from optimization.algorithm_optimizer import PerformanceEvaluator
    ev = PerformanceEvaluator.__new__(PerformanceEvaluator)
    m = ev.evaluate_algorithm('x', [])
    assert m.metadata.get('source') == 'no_data'
    assert m.overall_score == 0.0
