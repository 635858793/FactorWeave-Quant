"""迭代40:自报metrics校验/形态metadata隔离/enhanced波动时序口径。"""
import inspect


def _manager(tmp_path):
    from core.ai.continuous_learning_manager import ContinuousLearningManager
    return ContinuousLearningManager(storage_path=str(tmp_path))


def _version(version="1", acc=0.9, samples=100, assessed=True, active=False):
    from core.ai.continuous_learning_manager import ModelMetrics, ModelVersion
    return ModelVersion(
        model_id="m1", version=version, file_path="x",
        metrics=ModelMetrics(model_id="m1", version=version, accuracy=acc,
                             precision=acc, recall=acc, f1_score=acc,
                             sample_count=samples, assessed=assessed,
                             evaluation_source="temporal_oos" if assessed else ""),
        is_active=active)


def test_add_version_rejects_illegal_metrics(tmp_path):
    m = _manager(tmp_path)
    assert m.version_manager.add_version(_version(acc=1.5)) is False
    assert m.version_manager.add_version(_version(acc=float("nan"))) is False
    assert m.version_manager.add_version(_version(samples=-1)) is False
    bad = _version()
    bad.metrics.version = "other"
    assert m.version_manager.add_version(bad) is False
    assert m.version_manager.get_version_history("m1") == []


def test_add_version_cannot_bypass_activation_gate(tmp_path):
    m = _manager(tmp_path)
    assert m.version_manager.add_version(_version(active=True)) is True
    assert m.version_manager.get_active_version("m1") is None
    assert m.version_manager.activate_version("m1", "1") is True
    assert m.version_manager.get_active_version("m1").version == "1"


def test_best_version_only_assessed(tmp_path):
    m = _manager(tmp_path)
    m.version_manager.add_version(_version("1", acc=0.99, assessed=False))
    assert m.version_manager.get_best_version("m1") is None
    m.version_manager.add_version(_version("2", acc=0.6, assessed=True))
    assert m.version_manager.get_best_version("m1").version == "2"


def test_pattern_metadata_not_cross_type():
    from core.services.ai_prediction_service import AIPredictionService
    # metadata声明类型与目标不符=串用拒载;相符/未声明放行
    assert AIPredictionService._metadata_matches_type(
        {'model_type': 'price'}, 'pattern') is False
    assert AIPredictionService._metadata_matches_type(
        {'model_type': 'pattern'}, 'pattern') is True
    assert AIPredictionService._metadata_matches_type({}, 'pattern') is True


def test_volatility_cross_section_not_time_series():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    # 不同股票当日收益截面离散 != 时序波动;无历史=未评估最高风险
    positions = [
        {"quantity": 100, "price": 10.0, "daily_return": 0.09},
        {"quantity": 100, "price": 20.0, "daily_return": -0.09},
    ]
    assert mon._calculate_volatility_risk(positions) == 1.0
    # 有时序历史:低波动真低风险
    calm = [{"quantity": 100, "price": 10.0,
             "returns_history": [0.001, -0.001, 0.0005, -0.0005, 0.0, 0.001]}]
    assert mon._calculate_volatility_risk(calm) < 0.1
    wild = [{"quantity": 100, "price": 10.0,
             "returns_history": [0.05, -0.05, 0.04, -0.04, 0.03, -0.03]}]
    assert mon._calculate_volatility_risk(wild) == 1.0


def test_deploy_gate_rejects_nan_and_small_sample():
    from core.services.auto_training_pipeline import (
        AutoTrainingConfig, AutoTrainingPipeline)
    pipe = AutoTrainingPipeline.__new__(AutoTrainingPipeline)
    cfg = AutoTrainingConfig()
    good = {'test_accuracy': 0.9, 'test_f1': 0.9, 'test_basis': 'temporal_oos',
            'majority_baseline_accuracy': 0.5, 'test_balanced_accuracy': 0.9,
            'test_sample_count': 100}
    assert pipe._should_deploy_model(dict(good), cfg) is True
    assert pipe._should_deploy_model({**good, 'test_accuracy': float('nan')}, cfg) is False
    assert pipe._should_deploy_model({**good, 'test_accuracy': 1.5}, cfg) is False
    assert pipe._should_deploy_model({**good, 'test_sample_count': 5}, cfg) is False
    assert pipe._should_deploy_model({k: v for k, v in good.items()
                                      if k != 'test_sample_count'}, cfg) is False


def test_trade_record_idempotent_by_order_id():
    import threading
    from types import SimpleNamespace
    from core.services.trading_service import TradingService
    svc = TradingService.__new__(TradingService)
    svc._trade_history = []
    svc._trade_history_lock = threading.Lock()
    rec = SimpleNamespace(order_id='o1', trade_id='t1', timestamp=1)
    svc.add_trade_record(rec)
    svc.add_trade_record(SimpleNamespace(order_id='o1', trade_id='t2', timestamp=2))
    assert len(svc._trade_history) == 1


def test_risk_rule_missing_metric_unknown():
    from types import SimpleNamespace
    from core.risk_rule_manager import RiskRuleManager
    mgr = RiskRuleManager.__new__(RiskRuleManager)
    rule = SimpleNamespace(metric_name='var', operator='>', threshold_value=0.05)
    assert mgr._check_rule_condition(rule, {}) is None
    rule2 = SimpleNamespace(metric_name='var', operator='<', threshold_value=0.05)
    assert mgr._check_rule_condition(rule2, {}) is None
    assert mgr._check_rule_condition(rule, {'var': 0.1}) is True


def test_negative_cache_ttl_and_key_isolation():
    import time
    from core.services.negative_cache import NegativeCache
    c = NegativeCache(default_ttl=600)
    c.add("600519|D|365|None", ttl=0.05)
    assert "600519|D|365|None" in c
    assert "600519|W|365|None" not in c  # 跨周期不串
    time.sleep(0.06)
    assert "600519|D|365|None" not in c  # 过期不毒化
    c.add("600519|D|365|None")
    c.discard("600519")
    assert "600519|D|365|None" not in c


def test_completeness_denominator_includes_missing():
    from datetime import datetime
    from core.services.ai_selection_risk_control_service import (
        AISelectionRiskControlService)
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)

    class FakeDB:
        def execute_query(self, query, params):
            if 'daily_price_data' in query and 'COUNT' in query:
                return [('A', 30)]
            if 'MAX(date)' in query and 'daily_price_data' in query:
                return [('A', datetime.now().strftime('%Y-%m-%d'))]
            return []
    svc._database_service = FakeDB()
    stocks = ['A'] + [f'S{i}' for i in range(9)]
    assert abs(svc._check_price_data_completeness(stocks) - 0.1) < 1e-9
    assert abs(svc._check_data_timeliness(stocks) - 0.1) < 1e-9
    assert svc._check_fundamental_data_completeness(stocks) == 0.0


def test_concentration_uses_current_total_assets():
    from core.risk_monitoring.enhanced_risk_monitor import EnhancedRiskMonitor
    mon = EnhancedRiskMonitor.__new__(EnhancedRiskMonitor)
    mon._total_assets = 10_000_000  # 旧大账户状态不得稀释本次小组合
    positions = [{'quantity': 1000, 'price': 10.0}]
    assert mon._calculate_concentration_risk(positions, total_assets=10000) == 1.0
    # 无真实流动性指标=最高风险,小仓停牌不判低风险
    assert mon._calculate_liquidity_risk([{'quantity': 100, 'price': 10.0}]) == 1.0
