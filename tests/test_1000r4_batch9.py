"""批次9: 假胜率与KFold泄漏清理。"""
import pathlib


def test_no_buy_is_win():
    src = pathlib.Path('strategies/adj_vwap_strategies.py').read_text()
    assert '假设买入后价格上涨就是盈利' not in src
    assert 'realized_pnl' in src


def test_timeseries_split():
    src = pathlib.Path('core/ai/intelligent_selection/intelligent_selector.py').read_text()
    assert 'TimeSeriesSplit(n_splits=n_splits, gap=1)' in src
