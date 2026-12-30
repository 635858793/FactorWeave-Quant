"""批次7: 验证器fail-closed/袖套再平衡成本/优化器holdout。"""
import numpy as np
import pandas as pd


def test_sleeve_rebalance_costs():
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    idx = pd.date_range('2026-01-01', periods=5, freq='D')
    a = pd.Series([100, 200, 100, 200, 100], index=idx, dtype=float)
    b = pd.Series([100, 50, 100, 50, 100], index=idx, dtype=float)
    combined, _, _ = AISelectionBacktestService._simulate_sleeves(
        [a, b], 100.0, 'daily')
    # 零成本旧口径期末244.14; 计成本后必须更低
    assert combined.iloc[-1] < 244.14
    assert combined.iloc[-1] > 100


def test_validator_fail_closed():
    # 行为化:验证器不可用/判无效/抛异常一律拒绝,不静默放行
    import pytest
    from types import SimpleNamespace
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    eng = UnifiedBacktestEngine.__new__(UnifiedBacktestEngine)
    import logging
    eng.logger = logging.getLogger('t')
    df = pd.DataFrame({'close': [10.0, 11.0], 'signal': [0, 1]})
    eng.data_validator = None
    eng._validator_error = '未初始化'
    with pytest.raises(ValueError, match='拒绝未校验回测'):
        eng._preprocess_and_validate_data(df, 'signal', 'close')
    eng.data_validator = SimpleNamespace(
        validate_backtest_data=lambda *a, **k: SimpleNamespace(
            is_valid=False, errors=['坏数据']))
    with pytest.raises(ValueError, match='数据验证失败'):
        eng._preprocess_and_validate_data(df, 'signal', 'close')
    def _boom(*a, **k):
        raise RuntimeError('validator crash')
    eng.data_validator = SimpleNamespace(validate_backtest_data=_boom)
    with pytest.raises(ValueError, match='拒绝回测'):
        eng._preprocess_and_validate_data(df, 'signal', 'close')


def test_optimizer_last_fold_holdout():
    import pathlib
    src = pathlib.Path('backtest/backtest_optimizer.py').read_text()
    assert 'range(cv_folds, cv_folds + 1)' in src
    assert 'last_fold_holdout' in src
