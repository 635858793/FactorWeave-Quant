"""iter213 B路16项回归:盘口/ticker全校验、历史快照复核、repository
等价键/add校验/market互核/批量分组/空行业/有界列表、strict_json、
高级搜索全互核、assessed strict_bool、转换器strict/批量容器、
质量模型活引用/resolve回执/profile重复维度。

GUI 用 QT_QPA_PLATFORM=offscreen 构造/调用,未真跑界面交互。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import math
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest


@pytest.fixture(scope="module")
def qapp():
    from PyQt5.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


# ---- 1 huobi 24hr ticker ----
def test_1_huobi_ticker_bad_rows_partial():
    from plugins.data_sources.crypto.huobi_plugin import HuobiPlugin
    p = HuobiPlugin()
    p.config = {'api_endpoints': {'tickers': '/x'}}
    good = {'symbol': 'btcusdt', 'close': 100, 'open': 90, 'high': 110,
            'low': 80, 'vol': 1, 'amount': 2, 'count': 3}
    p._request = lambda *a, **k: {'status': 'ok', 'data': [
        good,
        {'symbol': 'ethusdt', 'close': -5, 'open': 90, 'high': 110,
         'low': 80, 'vol': 1, 'amount': 2, 'count': 3},
        {'symbol': 'BTCUSDT', 'close': 101, 'open': 90, 'high': 110,
         'low': 80, 'vol': 1, 'amount': 2, 'count': 3},
        {'symbol': '', 'close': float('inf'), 'open': 90, 'high': 110,
         'low': 80, 'vol': -1, 'amount': 2, 'count': 3},
        {'symbol': 'solusdt', 'close': True, 'open': 90, 'high': 110,
         'low': 80, 'vol': 1, 'amount': 2, 'count': 3},
        {'symbol': 'xrpusdt', 'close': 100, 'open': 90, 'high': 95,
         'low': 80, 'vol': 1, 'amount': 2, 'count': 3},
        'bad-row',
    ]}
    df = p.get_24hr_ticker()
    assert df['symbol'].tolist() == ['btcusdt']
    assert df.attrs['partial'] is True and df.attrs['degraded'] is True
    assert df.attrs['dropped_count'] == 6
    assert 'duplicate_symbol_conflict' in df.attrs['error']
    # 合法不误杀:字符串数值/相同重复去重披露
    p._request = lambda *a, **k: {'status': 'ok', 'data': [
        dict(good, close='100'), dict(good)]}
    df2 = p.get_24hr_ticker()
    assert len(df2) == 1 and df2.iloc[0]['price'] == 100
    assert df2.attrs['dropped_reasons'] == {'duplicate_symbol': 1}
    # 全坏带 error 不冒充空成功
    p._request = lambda *a, **k: {'status': 'ok', 'data': [
        {'symbol': 'x', 'close': -1, 'open': 1, 'high': 1, 'low': 1}]}
    df3 = p.get_24hr_ticker()
    assert df3.empty and df3.attrs.get('error')


# ---- 2 okx depth ----
def _okx(bids, asks):
    from plugins.data_sources.crypto.okx_plugin import OKXPlugin
    o = OKXPlugin()
    o.config = {'api_endpoints': {'books': '/x'}}
    o._request = lambda *a, **k: {'code': '0', 'data': [{
        'instId': 'BTC-USDT', 'ts': str(int(time.time() * 1000)),
        'bids': bids, 'asks': asks}]}
    return o.get_market_depth('BTC-USDT', limit=2)


def test_2_okx_depth_full_validation():
    # bool 量
    assert 'error' in _okx([['100', True]], [['101', '1']])
    # 隐藏交叉:首档不交叉,二档 bid 105 > ask 101
    assert 'error' in _okx([['100', '1'], ['105', '1']],
                           [['101', '1'], ['102', '1']])
    # 乱序 asks / 重复价
    assert 'error' in _okx([['100', '1'], ['99', '1']],
                           [['102', '1'], ['101', '1']])
    assert 'error' in _okx([['100', '1'], ['100', '2']], [['101', '1']])
    # 截断外隐藏乱序也拒绝
    assert 'error' in _okx(
        [['100', '1'], ['99', '1'], ['99.5', '1']],
        [['101', '1'], ['102', '1'], ['103', '1']])
    # 合法不误杀 + 截断披露
    ok = _okx([['100', '1'], ['99', '2'], ['98', '3']],
              [['101', '1'], ['102', '1'], ['103', '1']])
    assert ok['bids'] == [[100.0, 1.0], [99.0, 2.0]]
    assert ok['truncated'] is True and ok['partial'] is True


# ---- 3 wenhua depth ----
def _wenhua(bids, asks, ts=None, level=2):
    from plugins.data_sources.futures.wenhua_plugin import WenhuaPlugin
    w = WenhuaPlugin()
    w.config = {'api_endpoints': {'depth': '/x'}}
    w._request = lambda *a, **k: {'data': {
        'symbol': 'IF2401',
        'timestamp': int(time.time() * 1000) if ts is None else ts,
        'bids': bids, 'asks': asks}}
    return w.get_market_depth('IF2401', level=level)


def test_3_wenhua_depth_order_truncate_stale():
    assert 'error' in _wenhua([[99, 1], [100, 1]], [[101, 1], [102, 1]])
    assert 'error' in _wenhua([[100, 1], [100, 2]], [[101, 1], [102, 1]])
    assert 'error' in _wenhua([[100, True]], [[101, 1]])
    # level 真截断 + 量不截断 1.9
    ok = _wenhua([[100, 1.9], [99, 1], [98, 1]],
                 [[101, 1], [102, 1], [103, 1]], level=2)
    assert ok['bids'] == [[100.0, 1.9], [99.0, 1]]
    assert ok['truncated'] is True and ok['partial'] is True
    assert ok['degraded'] is True and ok['stale'] is False
    # 极旧标 stale/degraded
    old = _wenhua([[100, 1]], [[101, 1]], ts=1000000000000, level=5)
    assert old['stale'] is True and old['degraded'] is True
    assert old['timestamp_status'] == 'stale'
    # 合法新鲜不误杀
    fresh = _wenhua([[100, 1], [99, 1]], [[101, 1], [102, 1]], level=5)
    assert fresh['stale'] is False and fresh['degraded'] is False
    assert fresh['truncated'] is False


# ---- 4 enhanced realtime historical order book ----
def _order_book(row, symbol='600000', ts=None, depth=10):
    import core.services.enhanced_realtime_data_manager as erm
    mgr = erm.EnhancedRealtimeDataManager.__new__(
        erm.EnhancedRealtimeDataManager)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, q, params):
            class _R:
                def fetchone(self_inner):
                    return row
            return _R()

    class _CM:
        def get_connection(self, path):
            return _Conn()

    _orig = erm.get_connection_manager
    erm.get_connection_manager = lambda: _CM()
    try:
        return mgr.get_order_book(
            symbol, ts or datetime(2024, 1, 15, 10, 0), depth=depth)
    finally:
        erm.get_connection_manager = _orig


def test_4_order_book_db_row_recheck_and_depth_cap():
    req = datetime(2024, 1, 15, 10, 0)
    # 错票/未来/交叉/空/bool/乱序/重复 全拒绝降级
    assert _order_book(('000001.SZ', req, [[100, 1]], [[101, 1]], 'db')
                       )['error'] == 'order_book_symbol_mismatch'
    fut = _order_book(('600000', req + timedelta(days=1),
                       [[100, 1]], [[101, 1]], 'db'))
    assert fut['error'] == 'order_book_future_timestamp'
    assert fut['degraded'] is True and fut['stale'] is True
    assert 'error' in _order_book(('600000', req, [[105, 1]], [[101, 1]], 'db'))
    assert 'error' in _order_book(('600000', req, [], [[101, 1]], 'db'))
    assert 'error' in _order_book(('600000', req, [[100, True]], [[101, 1]], 'db'))
    assert 'error' in _order_book(
        ('600000', req, [[99, 1], [100, 1]], [[101, 1]], 'db'))
    assert 'error' in _order_book(
        ('600000', req, [[100, 1], [100, 2]], [[101, 1]], 'db'))
    assert _order_book(('600000', req, [[100, 1]], [[101, 1]], 'db'),
                       depth=0)['error'] == 'invalid_depth'
    assert _order_book(('600000', req, [[100, 1]], [[101, 1]], 'db'),
                       depth=True)['error'] == 'invalid_depth'
    # depth 上限 + 截断披露;JSON 字符串行合法
    ok = _order_book(('600000.SH', req, '[[100, 1], [99, 2]]',
                      '[[101, 1]]', 'db'), depth=10 ** 9)
    assert ok['bids'] == [[100.0, 1.0], [99.0, 2.0]]
    assert ok['effective_depth'] == 400 and ok['truncated'] is True
    assert ok['partial'] is True and ok['degraded'] is True
    # 合法新鲜不误杀;陈旧标 stale
    fresh = _order_book(('600000', req, [[100, 1]], [[101, 1]], 'db'))
    assert fresh['stale'] is False and fresh['degraded'] is False
    stale = _order_book(('600000', req - timedelta(hours=2),
                         [[100, 1]], [[101, 1]], 'db'))
    assert stale['stale'] is True and stale['degraded'] is True


# ---- repository helpers ----
def _stock_repo():
    from core.data.repository import StockRepository
    from loguru import logger
    repo = StockRepository.__new__(StockRepository)
    repo.logger = logger
    repo._stock_cache = {}
    repo._explicitly_disconnected = False
    repo.is_connected = lambda: True
    repo.data_manager = MagicMock()
    return repo


def _market_repo():
    from core.data.repository import MarketRepository
    from loguru import logger
    repo = MarketRepository.__new__(MarketRepository)
    repo.logger = logger
    repo._market_cache = {}
    repo._explicitly_disconnected = False
    repo.is_connected = lambda: True
    repo.data_manager = MagicMock()
    return repo


# ---- 5 delete alias cache ----
def test_5_delete_alias_invalidates_suffixed_cache():
    from core.data.models import StockInfo, MarketData
    repo = _stock_repo()
    repo._stock_cache = {
        '600000.SH': (StockInfo(code='600000.SH', name='x', market='SH'),
                      time.time()),
        '000001.SZ': (StockInfo(code='000001.SZ', name='y', market='SZ'),
                      time.time()),
    }
    repo.data_manager.delete_stock.return_value = True
    assert repo.delete_stock('600000') is True
    assert list(repo._stock_cache) == ['000001.SZ']
    # 反向:删带后缀,裸码缓存也失效;异市场同码保留
    repo._stock_cache = {
        '000001': (StockInfo(code='000001', name='y', market='SZ'), time.time()),
        '000001.SH': (object(), time.time()),  # 指数缓存键形态
        '000001.SZ': (StockInfo(code='000001.SZ', name='y', market='SZ'),
                      time.time()),
    }
    assert repo.delete_stock('000001.SZ') is True
    assert list(repo._stock_cache) == ['000001.SH']
    # market 同理(带日期键)
    mr = _market_repo()
    md = MarketData(date=datetime(2024, 1, 15), index_code='600000',
                    index_name='x', open=10, high=11, low=9, close=10.5,
                    volume=1, amount=2)
    mr._market_cache = {'600000.SH_20240115': md, '600001_20240115': md}
    mr.data_manager.delete_market_data.return_value = True
    assert mr.delete_market_data('600000', datetime(2024, 1, 15)) is True
    assert list(mr._market_cache) == ['600001_20240115']


# ---- 6 add reuse validation + mapping ----
def test_6_add_reuses_update_validation_and_mapping():
    repo = _stock_repo()
    repo.data_manager.add_stock.return_value = True
    # 身份冲突/坏类型/未知键/market 冲突全拒绝且不下传
    for bad in (
            {'code': '600000', 'symbol': '000001', 'name': 'x', 'market': 'SH'},
            {'code': '600000', 'name': 123, 'market': 'SH'},
            {'code': '600000', 'name': 'x', 'market': 'SZ'},
            {'code': '600000', 'name': 'x', 'market': 'SH', 'evil': 1},
            {'code': '600000', 'name': 'x', 'market': 'SH',
             'list_date': '2999-01-01'},
            {'name': 'x', 'market': 'SH'}):
        assert repo.add_stock(bad) is False
    repo.data_manager.add_stock.assert_not_called()
    # 合法样本:list_date 字符串/status 映射后下传
    assert repo.add_stock({'code': '600000', 'name': '浦发银行',
                           'market': 'SH', 'industry': '银行',
                           'list_date': '1999-11-10',
                           'status': 'active'}) is True
    sent = repo.data_manager.add_stock.call_args[0][0]
    assert sent['list_date'] == '1999-11-10' and sent['status'] == 'active'
    # 别名身份可 add,规范 code 下传
    assert repo.add_stock({'ts_code': '600001.SH', 'name': 'x',
                           'market': 'SH'}) is True
    assert repo.data_manager.add_stock.call_args[0][0]['code'] == '600001.SH'

    mr = _market_repo()
    mr.data_manager.add_market_data.return_value = True
    base = {'index_code': '600000', 'date': datetime(2024, 1, 15),
            'open': 10.2, 'high': 10.5, 'low': 10.0, 'close': 10.3,
            'volume': 1500000, 'amount': 15000000,
            'change': 0.15, 'change_pct': 1.5}
    for bad in (dict(base, close=-1), dict(base, symbol='000001'),
                {k: v for k, v in base.items() if k != 'volume'},
                dict(base, evil=1), dict(base, date='2999-01-01'),
                {'trade_date': '2024-01-15', 'close': 10}):
        assert mr.add_market_data(bad) is False
    mr.data_manager.add_market_data.assert_not_called()
    # 合法:index_code/date 映射 code/trade_date 下游契约
    assert mr.add_market_data(base) is True
    sent = mr.data_manager.add_market_data.call_args[0][0]
    assert sent['code'] == '600000' and sent['trade_date'] == '2024-01-15'
    assert sent['index_code'] == '600000'
    # 下游契约形态 code/trade_date 也可入
    assert mr.add_market_data(
        {'code': '600001', 'trade_date': '2024-01-15', 'open': 10,
         'high': 11, 'low': 9, 'close': 10.5, 'volume': 1,
         'amount': 2}) is True


# ---- 7 market identity/range ----
def test_7_market_identity_missing_alias_dup_order_inverted():
    mr = _market_repo()
    base = {'date': datetime(2024, 1, 15), 'open': 10, 'high': 11,
            'low': 9, 'close': 10.5, 'volume': 1, 'amount': 2}
    mr.data_manager.get_market_data.return_value = dict(base)
    assert mr.get_market_data('600000') is None
    assert mr.last_market_data_error == 'index_identity_missing'
    mr.data_manager.get_market_data.return_value = dict(
        base, index_code='600000.SH', symbol='600000.SZ')
    assert mr.get_market_data('600000') is None
    # 合法别名一致 + 日期字符串映射
    mr.data_manager.get_market_data.return_value = dict(
        base, index_code='600000', symbol='600000.SH', date='2024-01-15')
    got = mr.get_market_data('600000')
    assert got is not None and got.date == datetime(2024, 1, 15)

    rows = [
        dict(base, index_code='600000', date=datetime(2024, 1, 16)),
        dict(base, date=datetime(2024, 1, 15)),  # 身份缺失剔除
        dict(base, index_code='600000.SH', symbol='000001',
             date=datetime(2024, 1, 14)),  # 别名冲突剔除
        dict(base, symbol='600000.SH', date=datetime(2024, 1, 14)),
        dict(base, index_code='600000', date=datetime(2024, 1, 16),
             close=10.6, high=11),  # 同日冲突剔后行
        dict(base, index_code='600000', date=datetime(2024, 1, 14)),  # 相同去重
    ]
    mr.data_manager.get_market_data_range.return_value = rows
    out = mr.get_market_data_range('600000', datetime(2024, 1, 1),
                                   datetime(2024, 1, 31))
    assert [x.date.day for x in out] == [14, 16]  # 升序
    assert mr.last_market_range_dropped == 3
    assert mr.last_market_range_dedup_count == 1
    assert mr.last_market_range_partial is True
    # 倒置明确错误
    assert mr.get_market_data_range('600000', datetime(2024, 2, 1),
                                    datetime(2024, 1, 1)) == []
    assert 'invalid_range_inverted' in mr.last_market_range_error


# ---- 8 node_config strict json ----
def test_8_node_config_duplicate_keys_fail_closed(tmp_path):
    from distributed_node.node_config import NodeConfig
    f = tmp_path / 'node.json'
    f.write_text('{"auto_register": false, "auto_register": true,'
                 ' "host": "127.0.0.1", "host": "0.0.0.0"}',
                 encoding='utf-8')
    cfg = NodeConfig.load_from_file(str(f))
    assert cfg.auto_register is False and cfg.host == '127.0.0.1'
    assert '重复键' in cfg.config_load_error
    f.write_text('{"max_cpu_percent": NaN}', encoding='utf-8')
    cfg2 = NodeConfig.load_from_file(str(f))
    assert cfg2.auto_register is False and cfg2.config_load_error
    # 合法配置不误杀
    f.write_text('{"auto_register": true, "host": "127.0.0.1",'
                 ' "node_name": "n1"}', encoding='utf-8')
    cfg3 = NodeConfig.load_from_file(str(f))
    assert cfg3.auto_register is True and cfg3.node_name == 'n1'
    assert getattr(cfg3, 'config_load_error', None) is None


# ---- 9 advanced search ----
def test_9_advanced_search_identity_nan_dropped(qapp):
    from gui.dialogs.advanced_search_dialog import _clean_search_rows
    rows = [
        {'code': '600000', 'symbol': '000001', 'name': '冲突'},
        {'code': '', 'name': '空码'},
        {'symbol': '600001.SH', 'name': float('nan'), 'market': None,
         'industry': '银行', 'price': float('nan'), 'volume': True},
        {'code': '600002', 'name': '好', 'market': 'SH',
         'industry': '银行', 'price': 10},
        {'code': '600002.SH', 'name': '异名', 'market': 'SH',
         'industry': '银行', 'price': 10},
        {'ts_code': '000001.SZ', 'name': '平安', 'market': 'SZ',
         'industry': '银行', 'price': 12},
        12345,
    ]
    clean, dropped = _clean_search_rows(rows)
    assert [r['code'] for r in clean] == ['600001.SH', '600002', '000001.SZ']
    assert clean[0]['name'] == '600001.SH' and clean[0]['price'] is None
    assert clean[0]['volume'] is None
    assert 'identity_conflict' in dropped
    assert 'missing_or_bad_code' in dropped
    assert 'duplicate_conflict' in dropped
    assert 'invalid_price' in dropped
    # 合法不误杀
    clean2, dropped2 = _clean_search_rows([
        {'code': '600000', 'symbol': '600000.SH', 'name': '浦发',
         'market': 'SH', 'industry': '银行', 'price': 10}])
    assert len(clean2) == 1 and dropped2 == []


# ---- 10 pattern assessed strict ----
def test_10_pattern_assessed_false_string_not_real(qapp):
    import inspect
    from gui.widgets.analysis_tabs import pattern_tab
    src = inspect.getsource(pattern_tab)
    assert "pattern_stats.get('assessed') else" not in src
    assert src.count("strict_bool(pattern_stats.get('assessed'))") >= 3
    # 行为:简化回测 assessed="false" 不得标 real
    tab = pattern_tab.PatternAnalysisTab.__new__(pattern_tab.PatternAnalysisTab)
    tab.current_kdata = pd.DataFrame({'close': [10.0] * 10, 'signal': [0] * 10})
    tab._calculate_pattern_effectiveness = lambda p, s: {
        'total_valid_patterns': 0, 'successful_count': None,
        'success_rate': None, 'pattern_breakdown': {},
        'unevaluable_count': 1, 'assessed': 'false'}
    out = tab._run_simplified_backtest(
        [{'signal_type': 'buy'}], tab.current_kdata.copy(), 10)
    assert out['data_quality'] == 'unevaluated'


# ---- 11 batch equivalent identity ----
def test_11_batch_equivalent_identity_conflict_no_double_count():
    repo = _stock_repo()
    repo.data_manager.update_stock.return_value = True
    assert repo.batch_update_stocks([
        {'code': '600000', 'name': 'A'},
        {'code': '600000.SH', 'name': 'B'}]) == (0, 2)
    repo.data_manager.update_stock.assert_not_called()
    # 完全相同等价重复去重只计一次
    assert repo.batch_update_stocks([
        {'code': '600000', 'name': 'A'},
        {'code': '600000.SH', 'name': 'A'}]) == (1, 0)
    assert repo.data_manager.update_stock.call_count == 1
    # 异市场同码不误杀
    assert repo.batch_update_stocks([
        {'code': '000001.SZ', 'name': '平安'},
        {'code': '600001.SH', 'name': '邯郸'}]) == (2, 0)
    # batch delete 去重
    repo.data_manager.delete_stock.return_value = True
    assert repo.batch_delete_stocks(['600000', '600000.SH', '600001']) == (2, 0)

    mr = _market_repo()
    mr.data_manager.update_market_data.return_value = True
    upd = {'index_code': '600000', 'date': datetime(2024, 1, 15),
           'close': 10.5}
    assert mr.batch_update_market_data(
        [upd, dict(upd, index_code='600000.SH', close=10.6)]) == (0, 2)
    mr.data_manager.update_market_data.assert_not_called()
    assert mr.batch_update_market_data(
        [upd, dict(upd, index_code='600000.SH')]) == (1, 0)
    # 同身份不同日期合法
    assert mr.batch_update_market_data(
        [upd, dict(upd, date=datetime(2024, 1, 16))]) == (2, 0)


# ---- 12 empty industry ----
def test_12_empty_industry_not_full_pool():
    repo = _stock_repo()
    repo.data_manager.get_stock_list.return_value = [
        {'code': '600000', 'name': 'x', 'market': 'SH', 'industry': '银行'}]
    for bad in ('', '   ', None, 123):
        assert repo.get_stocks_by_industry(bad) == []
        assert repo.last_industry_error == 'invalid_industry:empty'
    # 合法行业不误杀
    out = repo.get_stocks_by_industry('银行')
    assert [s.code for s in out] == ['600000']


# ---- 13 bounded list conversion ----
def test_13_list_conversion_bounded_generator():
    from core.data.repository import _MAX_LIST_ITEMS
    repo = _stock_repo()
    gen = ({'code': f'{600000 + i}', 'name': 'x', 'market': 'SH'}
           for i in range(_MAX_LIST_ITEMS + 5000))
    repo.data_manager.get_stock_list.return_value = gen
    out = repo.get_stock_list()
    assert len(out) <= _MAX_LIST_ITEMS
    assert repo.last_stock_list_truncated is True
    assert repo.last_stock_list_partial is True
    assert 'truncated' in repo.last_stock_list_error
    # 无限 generator 也有界终止
    def _inf():
        i = 0
        while True:
            yield {'code': f'{600000 + i}', 'name': 'x', 'market': 'SH'}
            i += 1
    recs = repo._normalize_to_records(_inf())
    assert len(recs) == _MAX_LIST_ITEMS
    assert repo._normalize_truncated is True
    # 合法小列表不误杀
    repo.data_manager.get_stock_list.return_value = [
        {'code': '600000', 'name': 'x', 'market': 'SH'}]
    assert len(repo.get_stock_list()) == 1
    assert repo.last_stock_list_truncated is False
    assert repo.last_stock_list_partial is False


# ---- 14 model converters strict/alias ----
def test_14_converters_plugin_strict_and_alias_types():
    from core.data.model_converters import (
        FinancialStatementConverter, DataValidationError)
    base = {'symbol': '600000', 'report_date': '2024-01-01',
            'report_type': 'annual'}
    for bad_plugin in ('{"a":1,"a":2}', '{"a":NaN}', '{"a":Infinity}',
                       '{"a":1e999}', '[1,2]', {'a': float('nan')}, 123, True):
        with pytest.raises(DataValidationError):
            FinancialStatementConverter.from_dict(
                dict(base, plugin_specific_data=bad_plugin))
    ok = FinancialStatementConverter.from_dict(
        dict(base, plugin_specific_data='{"a": 1}'))
    assert ok.plugin_specific_data == {'a': 1}
    # bool/int 别名混淆拒绝
    with pytest.raises(DataValidationError):
        FinancialStatementConverter.from_dict(
            dict(base, total_revenue=True, operating_revenue=1))
    with pytest.raises(DataValidationError):
        FinancialStatementConverter.from_dict(
            {'code': True, 'symbol': 1, 'report_date': '2024-01-01',
             'report_type': 'annual'})
    # 身份等价别名合法,保留带后缀
    ok2 = FinancialStatementConverter.from_dict(
        {'code': '600000', 'symbol': '600000.SH',
         'report_date': '2024-01-01', 'report_type': 'annual'})
    assert ok2.symbol == '600000.SH'
    # 数值同值别名合法
    ok3 = FinancialStatementConverter.from_dict(
        dict(base, total_revenue=100, operating_revenue=100.0))
    assert float(ok3.operating_revenue) == 100.0


# ---- 15 converters batch container ----
def test_15_converters_batch_container_bounded():
    from core.data.model_converters import (
        BatchDataConverter, FinancialStatementConverter,
        DataValidationError)
    for bad in ('abc', {'a': 1}, None, 123):
        with pytest.raises(DataValidationError):
            BatchDataConverter.convert_financial_statements_batch(bad)
        with pytest.raises(DataValidationError):
            BatchDataConverter.convert_macro_economic_data_batch(bad)
        with pytest.raises(DataValidationError):
            BatchDataConverter.prepare_for_duckdb_insert(bad)
    # generator 合法有界消费,不崩 len
    row = {'symbol': '600000', 'report_date': '2024-01-01',
           'report_type': 'annual'}
    out = BatchDataConverter.convert_financial_statements_batch(iter([row]))
    assert len(out) == 1 and out.failed == 0 and out.total == 1
    out2 = BatchDataConverter.convert_financial_statements_batch((row,))
    assert len(out2) == 1
    # 超限 generator 明确抛错
    with pytest.raises(DataValidationError):
        BatchDataConverter.convert_financial_statements_batch(
            (row for _ in range(10001)))
    # from_dataframe 容器校验
    with pytest.raises(DataValidationError):
        FinancialStatementConverter.from_dataframe([row])
    df_out = FinancialStatementConverter.from_dataframe(pd.DataFrame([row]))
    assert len(df_out) == 1


# ---- 16 unified quality models ----
def test_16_quality_live_ref_resolve_receipt_profile_dup():
    from core.data.unified_quality_models import (
        UnifiedDataQualityMetrics, QualityIssue, QualityProfile,
        QualityBenchmark, QualityDimension, QualityDimensionScore,
        QualityCheckStatus)
    issue = QualityIssue(issue_id='i1', dimension='completeness',
                         level='low', title='t', description='d')
    score = QualityDimensionScore(
        dimension='completeness', score=0.9,
        status=QualityCheckStatus.COMPLETED, details={'x': [1]})
    m = UnifiedDataQualityMetrics(
        data_source='x', table_name='t', issues=[issue],
        dimension_scores={'completeness': score})
    # 活引用断开:外部改不污染内部
    issue.title = 'mutated'
    score.score = 0.1
    score.details['x'].append(2)
    assert m.issues[0].title == 't'
    assert m.dimension_scores[QualityDimension.COMPLETENESS].score == 0.9
    assert m.dimension_scores[QualityDimension.COMPLETENESS].details == {'x': [1]}
    got = m.get_unresolved_issues()
    got[0].title = 'mutated2'
    assert m.issues[0].title == 't'
    # resolve 回执:未知失败/首次成功/重复幂等不覆盖
    assert m.resolve_issue('nope')['success'] is False
    r1 = m.resolve_issue('i1')
    assert r1['success'] is True and r1['already_resolved'] is False
    r2 = m.resolve_issue('i1')
    assert r2['success'] is True and r2['already_resolved'] is True
    assert r2['resolved_at'] == r1['resolved_at']
    # profile 重复维度(字符串键+枚举键)拒绝
    with pytest.raises(ValueError):
        QualityProfile(profile_name='p', description='d', data_type='k',
                       dimension_weights={'completeness': 0.5,
                                          QualityDimension.COMPLETENESS: 0.9})
    # benchmark 活引用 + 重复 name 回执
    b = QualityBenchmark(name='b', description='d',
                         dimension='completeness', target_score=0.9,
                         minimum_score=0.8)
    prof = QualityProfile(profile_name='p', description='d', data_type='k',
                          benchmarks=[b],
                          dimension_weights={'completeness': 1.0})
    b.target_score = 0.1
    assert prof.benchmarks[0].target_score == 0.9
    assert prof.add_benchmark(QualityBenchmark(
        name='b', description='d', dimension='accuracy',
        target_score=0.9, minimum_score=0.8))['success'] is False
    assert prof.add_benchmark(QualityBenchmark(
        name='b2', description='d', dimension='accuracy',
        target_score=0.9, minimum_score=0.8))['success'] is True
    got_b = prof.get_benchmarks_by_dimension('completeness')
    got_b[0].target_score = 0.1
    assert prof.benchmarks[0].target_score == 0.9
    # from_dict 重复维度规范键拒绝
    data = m.to_dict()
    data['dimension_scores'] = {
        'completeness': data['dimension_scores']['completeness'],
        QualityDimension.COMPLETENESS:
            data['dimension_scores']['completeness']}
    with pytest.raises(ValueError):
        UnifiedDataQualityMetrics.from_dict(data)
    # 合法往返不误杀
    m2 = UnifiedDataQualityMetrics.from_json(m.to_json())
    assert m2.data_source == 'x'
    with pytest.raises(Exception):
        UnifiedDataQualityMetrics.from_json(
            '{"data_source":"x","data_source":"y"}')
