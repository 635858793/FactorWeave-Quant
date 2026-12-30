"""迭代56: attrs标记消费者/落库三态/基本面新鲜度门。"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd


def _mgr():
    from core.services.uni_plugin_data_manager import UniPluginDataManager
    m = UniPluginDataManager.__new__(UniPluginDataManager)
    m._asset_db_manager = MagicMock()
    return m


def _ctx(data_type):
    from core.plugin_types import AssetType
    return SimpleNamespace(data_type=data_type, asset_type=AssetType.STOCK_A,
                           symbol='600519', actual_plugin_id='p1')


def test_persist_tri_state():
    from core.plugin_types import DataType
    m = _mgr()
    # 不适用类型
    assert m._persist_fetched_data(_ctx(DataType.REAL_TIME_QUOTE), {}, {'a': 1}, None) == 'not_applicable'
    # 质量门拒绝
    m._asset_db_manager.store_standardized_data.return_value = False
    assert m._persist_fetched_data(_ctx(DataType.FUNDAMENTAL), {}, {'pe': 1}, None) == 'rejected_quality'
    # 落库异常
    m._asset_db_manager.store_standardized_data.side_effect = RuntimeError('disk full')
    assert m._persist_fetched_data(_ctx(DataType.FUNDAMENTAL), {}, {'pe': 1}, None) == 'failed_error'
    # 成功 + 基本面盖新鲜戳 + updated_time 写入
    m._asset_db_manager.store_standardized_data.side_effect = None
    m._asset_db_manager.store_standardized_data.return_value = 1
    result = {'pe': 2}
    assert m._persist_fetched_data(_ctx(DataType.FUNDAMENTAL), {}, result, None) == 'persisted'
    assert result['_stale_days'] == 0
    stored_df = m._asset_db_manager.store_standardized_data.call_args[0][0]
    assert 'updated_time' in stored_df.columns


def test_fundamental_stale_days_future_is_none():
    from core.asset_database_manager import AssetSeparatedDatabaseManager as M
    assert M._fundamental_stale_days({'updated_time': datetime.now() + timedelta(days=3)}) is None
    assert M._fundamental_stale_days({'updated_time': datetime.now() - timedelta(days=5)}) == 5
    assert M._fundamental_stale_days({}) is None


def test_get_latest_price_stale_rejected():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    old = pd.DataFrame({'datetime': [datetime.now() - timedelta(days=30)], 'close': [10.0]})
    m.get_kdata = lambda *a, **k: old
    assert m.get_latest_price('600519') is None
    fresh = pd.DataFrame({'datetime': [datetime.now()], 'close': [10.0]})
    m.get_kdata = lambda *a, **k: fresh
    assert m.get_latest_price('600519') == 10.0
    nodate = pd.DataFrame({'close': [10.0]})
    m.get_kdata = lambda *a, **k: nodate
    assert m.get_latest_price('600519') is None


def test_empty_stock_pool_not_cached():
    from core.services.unified_data_manager import UnifiedDataManager
    m = UnifiedDataManager.__new__(UnifiedDataManager)
    m._stock_info_cache = None
    m.get_stock_list = lambda: pd.DataFrame()
    assert m.get_stock_info('600519') is None
    assert m._stock_info_cache is None  # 空池不缓存,下次重试


def test_comprehensive_report_stale_degraded():
    import asyncio
    from core.plugin_types import AssetType
    from core.services.fundamental_data_manager import FundamentalDataManager
    m = FundamentalDataManager.__new__(FundamentalDataManager)

    async def fake_statements(symbol, report_type, n, asset_type, as_of='latest'):
        return pd.DataFrame([{'report_date': '2020-12-31', 'revenue': 1}])

    async def fake_ann(symbol, start_date=None, end_date=None):
        return [{'title': 'x'}]

    async def fake_ratings(symbol, start_date=None, end_date=None):
        return pd.DataFrame([{'rating': 'buy'}])

    m.get_financial_statements = fake_statements
    m.get_company_announcements = fake_ann
    m.get_analyst_ratings = fake_ratings
    m._generate_fundamental_summary = lambda d: {}
    out = asyncio.run(m.get_comprehensive_fundamental_data('600519', AssetType.STOCK_A))
    assert out['latest_report_date'] == '2020-12-31'
    assert out['report_stale'] is True
    assert out['degraded'] is True
    assert 'fetched_at' in out


def test_plugin_enabled_setter_preserves_error():
    from core.plugin_manager import PluginInfo, PluginStatus
    info = PluginInfo(name='x', version='1', description='', author='',
                      path='', status=PluginStatus.ERROR, config={}, dependencies=[])
    info.enabled = False
    assert info.status == PluginStatus.ERROR  # 错误不伪装成主动禁用


def test_compliance_unassessed_not_passed():
    from core.services.ai_selection_risk_control_service import AISelectionRiskControlService
    svc = AISelectionRiskControlService.__new__(AISelectionRiskControlService)
    svc._database_service = None
    svc._get_historical_returns = lambda stocks, days=30: {}
    out = svc._check_market_manipulation(['600519', '000001'])
    assert out['passed'] is False
    assert '未评估' in out['issue']


def test_writer_flush_exception_counts_failed():
    import threading
    import pandas as pd
    from core.importdata.database_writer import DatabaseWriterThread
    w = DatabaseWriterThread.__new__(DatabaseWriterThread)
    w._merge_buffer = {'k': [pd.DataFrame({'a': [1, 2, 3]})]}
    w._merge_lock = threading.Lock(); w._stats_lock = threading.Lock()
    w._total_records = 0; w._failed_records = 0; w._failed_writes = 0
    w._asset_manager = MagicMock()
    w._asset_manager.store_standardized_data.side_effect = RuntimeError('boom')
    assert w._flush_buffer_key('k', 'stock_a', 'kline') is False
    assert w._failed_records == 3
    assert 'k' not in w._merge_buffer


def test_compare_missing_metric_not_zero():
    from types import SimpleNamespace
    from core.services.ai_selection_backtest_service import AISelectionBacktestService
    svc = AISelectionBacktestService.__new__(AISelectionBacktestService)
    r1 = SimpleNamespace(unified_risk_metrics=SimpleNamespace(sharpe_ratio=1.0))
    r2 = SimpleNamespace(unified_risk_metrics=SimpleNamespace())
    out = svc.compare_backtest_results([r1, r2], ['sharpe_ratio'])
    assert out['sharpe_ratio']['values'] == [1.0, None]
    assert out['sharpe_ratio']['mean'] == 1.0
    assert out['sharpe_ratio']['missing_count'] == 1
