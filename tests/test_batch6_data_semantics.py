"""批次6 G2: TET映射/质量门/复权链/成交量/东财/baostock/通达信。"""
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from core.data.field_mapping_engine import FieldMappingEngine
from core.data_source_extensions import DataSourcePluginAdapter
from core.plugin_types import DataType
from core.tet_data_pipeline import TETDataPipeline
from core.services.unified_data_manager import UnifiedDataManager


def _pipeline():
    return TETDataPipeline.__new__(TETDataPipeline)


def test_prev_close_not_fuzzy_mapped_to_adj_close():
    pipe = TETDataPipeline(MagicMock())
    df = pd.DataFrame({
        'open': [10.0], 'high': [11.0], 'low': [9.0], 'close': [10.5],
        'volume': [1000], 'prev_close': [10.2], 'adj_close': [99.0],
        'is_st': [1], 'tradestatus': [1]})
    out = pipe.transform_data(df, MagicMock(data_type=DataType.HISTORICAL_KLINE))
    assert list(out.columns).count('adj_close') == 1
    assert out['prev_close'].iloc[0] == 10.2
    assert out['adj_close'].iloc[0] == 99.0
    assert out['is_st'].iloc[0] == 1
    assert out['tradestatus'].iloc[0] == 1


def test_quality_gate_rejects_nan_and_zero_price():
    pipe = _pipeline()
    base = {'open': [10.0], 'high': [11.0], 'low': [9.0],
            'close': [10.5], 'volume': [0]}  # 停牌量0合法
    assert pipe._is_kline_quality_acceptable(pd.DataFrame(base))
    for col, val in (('close', np.nan), ('close', 0.0),
                     ('open', np.inf), ('volume', np.nan)):
        bad = dict(base); bad[col] = [val]
        assert not pipe._is_kline_quality_acceptable(pd.DataFrame(bad)), col


def test_adapter_adjustment_forward_and_fail_closed():
    plugin = MagicMock()
    def _get(symbol, freq='D', start_date=None, end_date=None,
             count=None, adjustment='none'):
        return pd.DataFrame({'adj': [adjustment]})
    plugin.get_kdata = _get
    adapter = DataSourcePluginAdapter.__new__(DataSourcePluginAdapter)
    adapter.plugin = plugin; adapter.plugin_id = 'x'
    adapter.logger = MagicMock()
    assert adapter.get_kdata('600519', adjustment='qfq')['adj'][0] == 'qfq'
    assert adapter.get_kdata('600519', adjustment='bogus').empty

    plugin2 = MagicMock()
    plugin2.get_kdata = lambda symbol, freq='D': pd.DataFrame({'a': [1]})
    adapter.plugin = plugin2
    assert adapter.get_kdata('600519', adjustment='qfq').empty  # 不冒充
    assert not adapter.get_kdata('600519', adjustment='none').empty


def test_adapter_basic_health_not_always_healthy():
    adapter = DataSourcePluginAdapter.__new__(DataSourcePluginAdapter)
    adapter.plugin = object()  # 无任何探针
    adapter.plugin_id = 'x'; adapter.logger = MagicMock()
    assert adapter._basic_health_check().is_healthy is False


def test_baostock_minute_time_and_is_st_unknown():
    from plugins.data_sources.stock.baostock_plugin import BaostockPlugin
    plugin = BaostockPlugin.__new__(BaostockPlugin)
    df = pd.DataFrame({
        'date': ['2026-12-29', '2026-12-29'],
        'time': ['20261229093500000', '20261229094000000'],
        'open': ['10', '10.1'], 'high': ['10.2', '10.3'],
        'low': ['9.9', '10.0'], 'close': ['10.1', '10.2'],
        'volume': ['1000', '2000'], 'amount': ['10000', '20000']})
    out = plugin._standardize_kline_df(df.copy(), is_minute=True)
    assert len(out) == 2  # 旧: 全 NaT 被丢
    daily = pd.DataFrame({
        'date': ['2026-12-29'], 'open': ['10'], 'high': ['11'],
        'low': ['9'], 'close': ['10.5'], 'preclose': ['10.2'],
        'volume': ['1000'], 'amount': ['10000'],
        'isST': [''], 'tradestatus': ['1']})
    out2 = plugin._standardize_kline_df(daily.copy(), is_minute=False)
    assert pd.isna(out2['is_st'].iloc[0])  # 未知不填0冒充非ST
    assert out2['prev_close'].iloc[0] == 10.2


def test_baostock_unknown_adjustment_rejected(monkeypatch):
    import plugins.data_sources.stock.baostock_plugin as mod
    monkeypatch.setattr(mod, 'BAOSTOCK_AVAILABLE', True)
    plugin = mod.BaostockPlugin()
    before = plugin._stats['total_requests']
    out = plugin.get_kdata('600519', adjustment='bogus')
    assert out.empty
    assert plugin._stats['total_requests'] == before + 1


def test_eastmoney_pagination_volume_and_health():
    from plugins.data_sources.stock.eastmoney_plugin import (
        EastMoneyStockPlugin)
    plugin = EastMoneyStockPlugin.__new__(EastMoneyStockPlugin)
    plugin.config = {'base_url': 'http://x',
                     'api_urls': {'stock_list': '/list'}}
    plugin.timeout = 5; plugin.request_count = 0
    plugin.logger = MagicMock(); plugin.last_error = None
    plugin.initialized = True
    plugin.supported_markets = {'1': 'SH'}

    def fake_get(url, params=None, timeout=None):
        page = int(params['pn']); size = int(params['pz'])
        total = 2500
        start = (page - 1) * size
        rows = [{'f12': f'{i:06d}', 'f14': 'n', 'f5': 10}
                for i in range(start, min(start + size, total))]
        resp = MagicMock(status_code=200)
        resp.json = lambda: {'data': {'total': total, 'diff': rows}}
        return resp
    plugin.session = MagicMock()
    plugin.session.get = fake_get
    df = plugin.get_stock_list()
    assert len(df) == 2500  # 分页取全, 不截断
    assert df['volume'].iloc[0] == 1000  # 10手 -> 1000股

    plugin.session.get = MagicMock(side_effect=ConnectionError('down'))
    assert plugin.health_check().is_healthy is False  # 异常不假健康
    stats = plugin.get_statistics()
    assert stats['success_rate'] is None  # 不编造


def test_eastmoney_unknown_adjustment_rejected():
    from plugins.data_sources.stock.eastmoney_plugin import (
        EastMoneyStockPlugin)
    plugin = EastMoneyStockPlugin.__new__(EastMoneyStockPlugin)
    plugin.request_count = 0; plugin.logger = MagicMock()
    plugin.last_error = None
    assert plugin.get_kline_data('600519', adjustment='both').empty
    assert plugin.get_supported_adjustment_types() == ['qfq', 'hfq', 'none']


def test_tongdaxin_market_single_source():
    from plugins.data_sources.stock.tongdaxin_plugin import (
        TongdaxinStockPlugin)
    plugin = TongdaxinStockPlugin.__new__(TongdaxinStockPlugin)
    plugin.logger = MagicMock()
    assert plugin._convert_symbol_to_tdx_format('900901') == (1, '900901')
    assert plugin._convert_symbol_to_tdx_format('180001') == (0, '180001')
    assert plugin._convert_symbol_to_tdx_format('600519.SH') == (1, '600519')
    with pytest.raises(ValueError):
        plugin._convert_symbol_to_tdx_format('920001')
    with pytest.raises(ValueError):
        plugin._convert_symbol_to_tdx_format('123456')
    assert plugin.get_supported_adjustment_types() == ['none']
    labelled = TongdaxinStockPlugin._label_unadjusted(
        pd.DataFrame({'close': [1.0]}), 'qfq')
    assert labelled['adj_type'][0] == 'none'
    assert labelled['adj_requested'][0] == 'qfq'


def test_corrected_existing_rows_detected():
    db = pd.DataFrame({'datetime': pd.to_datetime(['2026-12-29']),
                       'open': [10.0], 'close': [10.5], 'volume': [100]})
    merged = pd.DataFrame({'datetime': pd.to_datetime(['2026-12-29']),
                           'open': [10.0], 'close': [10.8], 'volume': [100]})
    out = UnifiedDataManager._corrected_existing_rows(db, merged, True)
    assert len(out) == 1 and out['close'].iloc[0] == 10.8
    same = UnifiedDataManager._corrected_existing_rows(db, db.copy(), True)
    assert same.empty
