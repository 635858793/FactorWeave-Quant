"""迭代173回归:身份回退/时区/脱敏/评估口径/公式注入等行为级测试。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import numpy as np
import pandas as pd
import pytest


def test_fusion_naive_local_timestamp_not_future():
    from datetime import datetime
    from core.ai.intelligent_selection.fusion_engine import _valid_predictions
    class P:
        metadata = {}; score = 0.9; prediction_value = 1.0
        timestamp = datetime.now(); model_type = 'a'
    valid, excluded = _valid_predictions([P()])
    assert len(valid) == 1 and not excluded


def test_masking_string_fields_and_set():
    from core.services.data_masking_service import DataMaskingService
    svc = DataMaskingService.__new__(DataMaskingService)
    svc._masking_rules = {}; svc._custom_rules = {}; svc._metrics = {'error_count': 0}
    svc._ensure_initialized = lambda: None
    svc.increment_operation_count = lambda: None
    class Bus:
        def publish(self, *a, **k): pass
    svc._event_bus = Bus()
    out = svc.mask_data({'phone': '13812345678', 'x': {('phone', '13812345678')}}, 'phone')
    assert '13812345678' not in str(out)


def test_accuracy_no_compression_and_f1_zero():
    from core.ai.intelligent_selection.performance_evaluator import (
        AccuracyCalculator, F1ScoreCalculator, PrecisionCalculator)
    pred = [{'value': 1}, {'value': None}, {'value': 2}]
    act = [{'value': 1}, {'value': None}, {'value': 0.5}]
    assert AccuracyCalculator().calculate(pred, act) is None
    p2 = [{'value': 1}, {'value': 2}, {'value': 1}]
    a2 = [{'value': 3}, {'value': 2}, {'value': 3}]
    assert F1ScoreCalculator().calculate(p2, a2) == 0.0
    assert PrecisionCalculator().calculate(p2, a2[:2]) is None


def test_balance_samples_rejects_nan_label():
    from data.data_preprocessing import balance_samples
    with pytest.raises((ValueError, RuntimeError)):
        balance_samples(np.ones((6, 2)), np.array([0, 0, 1, 1, np.nan, np.nan]))


def test_outliers_inf_to_nan():
    from data.data_preprocessing import detect_and_handle_outliers
    out = detect_and_handle_outliers(pd.Series([1.0, np.inf, 2.0, 3.0]))
    assert not np.isinf(out.to_numpy(dtype=float)).any()


def test_config_repr_no_secret():
    from core.trading.interfaces.ctp_config import CTPConfig
    from core.trading.simnow_config import SimNowConfig
    assert 'FAKEPASS123' not in repr(CTPConfig(password='FAKEPASS123', auth_code='AUTHXYZ'))
    assert 'AUTHXYZ' not in repr(CTPConfig(password='x', auth_code='AUTHXYZ'))
    cfg = SimNowConfig(password='FAKEPASS123', auth_code='AUTHXYZ')
    assert 'FAKEPASS123' not in repr(cfg) and 'AUTHXYZ' not in repr(cfg)
    assert cfg.to_dict()['auth_code'] == '***'


def test_node_receipt_contradiction_and_conflict_status():
    from distributed_node.node_server import _receipt_ok, _conflict_matches
    assert _receipt_ok({'success': True, 'status': 'failed', 'node_id': 'n1'}, 'n1') is False
    assert _receipt_ok({'success': True, 'status': 'active', 'node_id': 'n1'}, 'n1') is True
    class C:
        node_id = 'n1'; port = 9000; capabilities = []
    node = {'node_id': 'n1', 'port': 9000, 'host': '127.0.0.1', 'capabilities': [], 'status': ''}
    assert _conflict_matches(node, C()) is False


def test_risk_exporter_formula_escape(tmp_path):
    from core.risk_exporter import RiskExporter
    exp = RiskExporter.__new__(RiskExporter)
    exp.output_dir = str(tmp_path)
    report = {'alerts': [{'created_at': '2027-01-01', 'rule_name': '=2+2',
                           'metric_name': 'x', 'alert_level': 'HIGH',
                           'message': '=HYPERLINK("http://evil.example","x")'}]}
    path = exp._export_to_excel(report, 't173')
    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = wb['告警记录']
    assert ws.cell(row=2, column=2).data_type != 'f'
    assert ws.cell(row=2, column=5).data_type != 'f'


def test_validator_results_time_identity_gate():
    from backtest.backtest_validator import ProfessionalBacktestValidator
    v = ProfessionalBacktestValidator()
    n = 24
    dates = pd.date_range('2020-01-01', periods=n, freq='D')[::-1]
    results = pd.DataFrame({'date': dates, 'equity': np.linspace(100, 200, n),
                            'symbol': ['600000.SH', '000001.SZ'] * 12})
    trades = [{'price': 10.0, 'quantity': 100, 'timestamp': '2020-01-02',
               'side': 'buy', 'symbol': '600000.SH'}]
    r = v.validate_backtest_results(results, trades)
    assert r.is_valid is False and r.quality_score < 100


def test_market_detector_panel_rejected():
    from core.ai.intelligent_selection.market_detector import VolatilityAnalyzer
    va = VolatilityAnalyzer({})
    k = pd.DataFrame({'close': [10.0] * 30 + [100.0] * 30,
                      'symbol': ['600000.SH'] * 30 + ['000001.SZ'] * 30})
    assert va.analyze(k).status == 'unverified'


def test_async_cleanup_not_fake_success():
    from backtest.resource_manager import BacktestResourceManager as ResourceManager
    rm = ResourceManager.__new__(ResourceManager)
    rm._cleanup_callbacks = []; rm._threads = []; rm._temp_files = []
    rm._resources = []; rm.last_cleanup_errors = []; rm._cleaned = False
    async def cb():
        pass
    rm._cleanup_callbacks = [cb]
    rm._cleanup_callbacks_safe()
    assert rm.last_cleanup_errors and len(rm._cleanup_callbacks) == 1


def test_dependency_name_len():
    from core.strategy.strategy_dependency_manager import (
        StrategyDependencyGraph, StrategyDependency, DependencyType)
    g = StrategyDependencyGraph()
    with pytest.raises(ValueError):
        g.add_dependency(StrategyDependency(
            strategy_name='a', dependency_name='x' * 300,
            dependency_type=DependencyType.REQUIRED))
