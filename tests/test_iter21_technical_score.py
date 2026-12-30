"""台账迭代21回归: technical常数改名score + 形态dict标注 + 构造即健康降级。"""
import asyncio
from datetime import datetime

import numpy as np
import pandas as pd


def test_technical_dataclass_score_not_confidence():
    from core.agents.technical_agent import (
        ChartPattern, TechnicalAnalysisResult, TechnicalIndicator,
        TechnicalSignal, TrendDirection,
    )
    ind = TechnicalIndicator(name="RSI", value=25.0, signal=TechnicalSignal.BUY,
                             score=0.8, description="超卖")
    assert ind.score == 0.8 and ind.confidence is None
    assert ind.confidence_calibrated is False
    pat = ChartPattern(pattern_type="double_bottom", pattern_name="双重底",
                       signal=TechnicalSignal.BUY, score=0.7)
    assert pat.score == 0.7 and pat.confidence is None
    res = TechnicalAnalysisResult(
        stock_code="600519", analysis_time=datetime.now(), current_price=10.0,
        trend_direction=TrendDirection.UPTREND, overall_signal=TechnicalSignal.BUY,
        indicators=[ind], patterns=[pat], support_resistance_levels={},
        volume_analysis={}, recommendations=[], score=0.727)
    assert res.score == 0.727 and res.confidence is None


def test_technical_aggregate_band_and_alias():
    from core.agents.technical_agent import TechnicalAnalysisAgent
    agent = TechnicalAnalysisAgent()
    n = 150
    close = pd.Series(np.linspace(10, 20, n))
    df = pd.DataFrame({"open": close, "high": close * 1.01,
                       "low": close * 0.99, "close": close,
                       "volume": np.full(n, 100000.0)})
    indicators = asyncio.run(agent._calculate_indicators(df))
    assert indicators and all(i.confidence is None for i in indicators)
    assert all(0.5 <= i.score <= 0.8 for i in indicators)
    score = agent._calculate_score(indicators, [])
    assert 0.5 <= score <= 0.8  # 常数档位均值窄带,非概率
    assert agent._calculate_confidence(indicators, []) == score  # 旧名别名同值


def test_pattern_dict_score_annotated():
    from analysis.pattern_recognition import PatternRecognizer
    rec = PatternRecognizer()
    result = rec._convert_dict_to_pattern_result({
        "pattern_type": "hammer", "pattern_name": "锤子线",
        "pattern_category": "K线形态", "signal_type": "buy",
        "confidence": None, "score": 0.75,
        "confidence_source": "rule_prior_unvalidated",
        "confidence_calibrated": False,
        "index": 3, "price": 10.0, "start_index": 3, "end_index": 3,
    })
    assert result is not None
    assert result.score == 0.75 and result.confidence == 0.75  # 内部字段承接score
    assert result.confidence_calibrated is False


def test_monitoring_construct_only_degraded():
    from core.services.bettafish_monitoring_service import BettaFishMonitoringService
    svc = BettaFishMonitoringService.__new__(BettaFishMonitoringService)
    result = asyncio.run(svc._check_technical_agent_health())
    assert result["healthy"] is True and result["degraded"] is True
    assert result["metadata"]["check_level"] == "import_construct_only"
    assert result["metadata"]["functional_probe"] == "not_run"
    assert "initialization_status" not in result["metrics"]


def test_legacy_adapter_unknown_not_connected():
    from core.services.legacy_datasource_adapter import LegacyDataSourceAdapter
    ad = LegacyDataSourceAdapter(object(), 'sina')
    assert ad.is_connected() is False  # 无检查方法不假设连接
    info = ad.get_connection_info()
    assert info.connection_time is None and info.last_activity is None
    stats = ad.get_statistics()
    assert stats["total_requests"] is None and stats["uptime"] is None
    assert ad.health_check().is_healthy is False


def test_base_service_health_exception_degraded():
    from core.services.base_service import BaseService

    class Boom(BaseService):
        def _do_health_check(self):
            raise RuntimeError("probe boom")

    svc = Boom.__new__(Boom)
    # 最小初始化 perform_health_check 所需字段
    import threading
    from datetime import datetime as _dt
    svc._name = "boom"; svc._service_id = "boom-1"
    svc._initialized = True; svc._disposed = False
    svc._initialization_time = _dt.now(); svc._last_health_check = None
    svc._metrics = {"error_count": 0, "last_error": None}
    svc._lock = threading.Lock()
    status = svc.perform_health_check()
    assert status["status"] == "degraded"
    assert "probe boom" in status["custom_health_error"]


def test_data_quality_accuracy_no_default_score():
    import pandas as pd
    from core.risk.data_quality_monitor import DataQualityMonitor
    mon = DataQualityMonitor.__new__(DataQualityMonitor)
    from loguru import logger as _lg
    mon.logger = _lg
    assert mon._assess_kline_accuracy(pd.DataFrame(
        columns=['open', 'high', 'low', 'close'])) == 0.0  # 空表不给满分
    assert mon._assess_generic_accuracy(pd.DataFrame({'a': ['x']})) == 0.0
    assert mon._assess_accuracy(None, 'kline') == 0.0  # 异常不给0.8默认分
