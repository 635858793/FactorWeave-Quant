"""台账 D6/A7/N2/B11 回归。"""
import asyncio, pytest
from core.services.fundamental_data_manager import FundamentalDataManager
from core.plugin_types import AssetType

def test_standardize_fundamental_exists_and_normalizes():
    out = FundamentalDataManager._standardize_fundamental(
        {'symbol':'600519','REPORT_DATE':'2026-09-30','revenue':'1,234.5'}, None, 'eastmoney')
    assert out['report_date']=='2026-09-30' and out['revenue']==1234.5
    assert FundamentalDataManager._validate_fundamental(out, None)
    assert not FundamentalDataManager._validate_fundamental({}, None)

def test_as_of_none_fail_closed():
    mgr = FundamentalDataManager.__new__(FundamentalDataManager)
    with pytest.raises(ValueError):
        asyncio.run(mgr.get_financial_statements('600519','income_statement',4,AssetType.STOCK_A))

def test_scheduler_strategy_field_default():
    from core.services.incremental_update_scheduler import ScheduledTask
    from core.services.incremental_data_analyzer import DownloadStrategy
    t = ScheduledTask(task_id='t',name='n',symbols=[],data_type='k',frequency='日线',
                      schedule_time='09:30',schedule_days=[])
    assert t.download_strategy == DownloadStrategy.LATEST_ONLY
