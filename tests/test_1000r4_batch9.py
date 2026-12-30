"""批次9: 假胜率与KFold泄漏清理。"""
import pathlib


def test_no_buy_is_win():
    src = pathlib.Path('strategies/adj_vwap_strategies.py').read_text()
    assert '假设买入后价格上涨就是盈利' not in src
    assert 'realized_pnl' in src


def test_timeseries_split():
    src = pathlib.Path('core/ai/intelligent_selection/intelligent_selector.py').read_text()
    assert 'TimeSeriesSplit(n_splits=n_splits, gap=1)' in src
    # 行为: gap=1 时训练末与测试首之间至少隔1样本(防标签泄漏)
    from sklearn.model_selection import TimeSeriesSplit
    import numpy as np
    X = np.arange(30).reshape(-1, 1)
    for train_idx, test_idx in TimeSeriesSplit(n_splits=3, gap=1).split(X):
        assert test_idx[0] - train_idx[-1] >= 2
