"""迭代50: failed_records单位分离 + 删参数零行不报成功。"""
from core.importdata.models import TaskExecutionResult, TaskExecutionStatus


def test_failed_rows_blocks_success_without_polluting_symbol_unit():
    r = TaskExecutionResult(task_id="t", status=TaskExecutionStatus.COMPLETED,
                            total_records=1, processed_records=1,
                            failed_records=0, failed_rows=800)
    assert r.success is False
    assert r.failed_records == 0  # 股票单位不被行数污染
    assert r.progress == 100.0


def test_clean_result_success():
    r = TaskExecutionResult(task_id="t", status=TaskExecutionStatus.COMPLETED,
                            total_records=2, processed_records=2)
    assert r.success is True


def test_negative_cache_short_default_and_reason():
    from core.services.negative_cache import NegativeCache
    c = NegativeCache()
    assert c.default_ttl == 60.0
    c.add("600519|D|365|None", reason="empty_or_error")
    assert "600519|D|365|None" in c
    assert c.reason("600519|D|365|None") == "empty_or_error"
    c.discard("600519")
    assert "600519|D|365|None" not in c


def test_empty_quality_dimensions_not_full_score():
    import pandas as pd
    from core.risk.data_quality_monitor import DataQualityMonitor
    m = DataQualityMonitor.__new__(DataQualityMonitor)
    assert m._assess_consistency(pd.DataFrame(), "kline") == 0.0
