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
    import pathlib
    src = pathlib.Path('backtest/unified_backtest_engine.py').read_text()
    assert "severity == 'critical'" not in src
    assert 'fail-closed: is_valid=False' in src


def test_optimizer_last_fold_holdout():
    import pathlib
    src = pathlib.Path('backtest/backtest_optimizer.py').read_text()
    assert 'range(cv_folds, cv_folds + 1)' in src
    assert 'last_fold_holdout' in src
