"""迭代38:自动激活证据门/隐式标签不编造/面板标签/内存未知保守。"""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest


def _manager(tmp_path):
    from core.ai.continuous_learning_manager import ContinuousLearningManager
    m = ContinuousLearningManager.__new__(ContinuousLearningManager)
    import threading, queue
    from concurrent.futures import ThreadPoolExecutor
    from core.ai.continuous_learning_manager import (
        DataDriftDetector, ModelVersionManager, PerformanceMonitor)
    m.storage_path = str(tmp_path)
    m.drift_detector = DataDriftDetector()
    m.performance_monitor = PerformanceMonitor()
    m.version_manager = ModelVersionManager(str(tmp_path))
    m.learning_tasks = queue.PriorityQueue()
    m.active_tasks = {}
    m.task_executor = ThreadPoolExecutor(max_workers=1)
    m.config = {'auto_activation': True, 'model_retention_count': 5}
    m.is_running = False
    m.scheduler_thread = None
    m._lock = threading.Lock()
    return m


def _task_result(acc, f1, samples, version="2"):
    from core.ai.continuous_learning_manager import (
        LearningMode, LearningTask, LearningTrigger, ModelMetrics)
    task = LearningTask(task_id="t1", model_id="m1",
                        learning_mode=LearningMode.OFFLINE,
                        trigger=LearningTrigger.MANUAL, data_source="x")
    metrics = ModelMetrics(model_id="m1", version=version, accuracy=acc,
                           precision=acc, recall=acc, f1_score=f1,
                           sample_count=samples, assessed=True,
                           evaluation_source='temporal_oos')
    return task, {'metrics': metrics}


def _seed_active(m, acc=0.6, f1=0.6):
    from core.ai.continuous_learning_manager import ModelMetrics, ModelVersion
    v = ModelVersion(model_id="m1", version="1", file_path="x",
                     metrics=ModelMetrics(model_id="m1", version="1",
                                          accuracy=acc, precision=acc,
                                          recall=acc, f1_score=f1,
                                          sample_count=100, assessed=True,
                                          evaluation_source='temporal_oos'),
                     is_active=True)
    m.version_manager.add_version(v)
    m.version_manager.activate_version("m1", "1")


def test_auto_activation_rejects_no_samples(tmp_path):
    m = _manager(tmp_path)
    _seed_active(m)
    task, result = _task_result(0.99, 0.99, samples=0)
    m._create_new_model_version(task, result)
    assert m.version_manager.get_active_version("m1").version == "1"


def test_auto_activation_rejects_first_version_no_baseline(tmp_path):
    m = _manager(tmp_path)
    task, result = _task_result(0.99, 0.99, samples=500)
    m._create_new_model_version(task, result)
    assert m.version_manager.get_active_version("m1") is None


def test_auto_activation_requires_accuracy_and_f1(tmp_path):
    m = _manager(tmp_path)
    _seed_active(m, acc=0.6, f1=0.6)
    task, result = _task_result(0.9, 0.5, samples=500)  # f1退步
    m._create_new_model_version(task, result)
    assert m.version_manager.get_active_version("m1").version == "1"
    task, result = _task_result(0.9, 0.7, samples=500, version="3")
    m._create_new_model_version(task, result)
    assert m.version_manager.get_active_version("m1").version == "3"


def test_implicit_rating_unknown_type_and_error_are_none():
    from core.services.recommendation_model_trainer import RecommendationModelTrainer
    t = RecommendationModelTrainer.__new__(RecommendationModelTrainer)
    bad = SimpleNamespace(interaction_type="teleport", duration=None, rating=None)
    assert t._calculate_implicit_rating(bad) is None
    boom = SimpleNamespace(interaction_type="like", duration="x", rating=None)
    assert t._calculate_implicit_rating(boom) is None
    ok = SimpleNamespace(interaction_type="like", duration=None, rating=None)
    assert t._calculate_implicit_rating(ok) == pytest.approx(0.8)


def _collector(price_data):
    from core.services.training_data_collector import TrainingDataCollector
    c = TrainingDataCollector.__new__(TrainingDataCollector)
    c._data_manager = MagicMock()
    c._data_manager.get_data_async = AsyncMock(return_value=price_data)
    c._get_stock_name = AsyncMock(return_value="测试")
    c._get_fundamental_data = AsyncMock(return_value={'market_cap': 1e10})
    c._calculate_features = AsyncMock(return_value={'f1': 1.0})
    return c


def _prices(n=200):
    idx = pd.bdate_range("2024-01-01", periods=n)
    close = 10.0 * (1.004 ** np.arange(n))  # 稳定上涨,20日收益>5%
    return pd.DataFrame({'close': close, 'open': close, 'high': close,
                         'low': close, 'volume': 1000.0}, index=idx)


def test_panel_samples_non_overlapping_and_sorted():
    c = _collector(_prices(200))
    samples = asyncio.run(c.collect_panel_samples("600519", stride=20, max_points=5))
    assert len(samples) == 5
    ts = [s.timestamp for s in samples]
    assert ts == sorted(ts)
    gaps = [(b - a).days for a, b in zip(ts, ts[1:])]
    assert all(g >= 20 for g in gaps)  # 标签窗不重叠(交易日步长20)
    assert all(s.label == 1.0 for s in samples)
    # 历史时点基本面不回填当前快照
    assert samples[0].market_cap == 0.0
    assert samples[-1].market_cap == 1e10


def test_panel_rejects_bad_stride():
    c = _collector(_prices(200))
    with pytest.raises(ValueError):
        asyncio.run(c.collect_panel_samples("600519", stride=0))


def test_empty_features_sample_rejected():
    c = _collector(_prices(200))
    c._calculate_features = AsyncMock(return_value={})
    assert asyncio.run(c._collect_stock_data("600519", 252, 0.05, 0.30)) is None


def test_memory_unknown_is_max_pressure(monkeypatch):
    import builtins
    from core.advanced_optimization.performance.virtualization import (
        ChunkRenderer)
    r = SimpleNamespace()  # 方法不依赖实例状态,避开QObject初始化
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "psutil":
            raise ImportError("no psutil")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert ChunkRenderer._get_memory_usage(r) == 1.0


def test_bettafish_default_risk_unknown_not_low():
    from core.agents.bettafish_agent import BettaFishAgent
    a = BettaFishAgent.__new__(BettaFishAgent)
    d = a._default_risk_assessment()
    assert d["data_available"] is False
    for k in ("market_risk", "liquidity_risk", "credit_risk",
              "operational_risk", "concentration_risk"):
        assert d[k] == "unknown"



def test_config_impact_fallback_max_risk():
    from core.ai.config_impact_analyzer import (
        ConfigImpactAnalyzer, ImpactSeverity)
    a = ConfigImpactAnalyzer.__new__(ConfigImpactAnalyzer)
    orig = SimpleNamespace(to_dict=lambda: {})
    out = a._create_fallback_analysis(orig, orig)
    assert out.overall_risk_score == 1.0
    assert out.overall_impact_severity == ImpactSeverity.CRITICAL


def test_data_validator_missing_columns_zero_subscore():
    from core.data_validator import ProfessionalDataValidator
    v = ProfessionalDataValidator.__new__(ProfessionalDataValidator)
    v.validation_rules = {"kline_data": {"max_price_change": 0.21}}
    df = pd.DataFrame({"close": [1.0, 1.1, 1.2]})
    errors, warnings = [], []
    assert v._validate_consistency(df, errors, warnings) == 0.0
    assert v._validate_timeseries(df, errors, warnings) == 0.0
    df2 = pd.DataFrame({"open": [1.0]})
    assert v._validate_reasonableness(df2, "600519", errors, warnings) == 0.0
    # DatetimeIndex单调递增是有效时间轴
    df3 = pd.DataFrame({"close": [1.0, 1.1]},
                       index=pd.bdate_range("2024-01-01", periods=2))
    assert v._validate_timeseries(df3, errors, warnings) == 100.0


def test_risk_control_unknown_regime_tightens_stop():
    from core.risk_control import RiskControlStrategy
    rc = RiskControlStrategy()
    assert rc._detect_market_regime({}) == 'unknown'
    assert rc._detect_market_regime({'market_risk': {'beta': 'x', 'volatility': 0.2}}) == 'unknown'
    # 指标缺失保守5%止损,不假设中性vol/beta
    assert rc.calculate_stop_loss('600519', 100.0, 100, {}) == pytest.approx(95.0)
    assert rc.calculate_stop_loss('600519', 100.0, -100, {}) == pytest.approx(105.0)


def test_announcement_exception_unknown_not_neutral():
    from core.services.announcement_parser import AnnouncementParser, ParsedAnnouncement
    p = AnnouncementParser.__new__(AnnouncementParser)
    p.positive_words = None  # 触发异常
    p.negative_words = set()
    score, label = p._analyze_sentiment("标题", "内容")
    assert score is None and label == "未知"
    d = ParsedAnnouncement(original_title="t", original_content="c",
                           category="其他公告", subcategory="",
                           confidence_score=0.0)
    assert d.sentiment_score is None and d.sentiment_label == "未知"
    assert d.importance_level == 5


def test_config_impact_severity_fail_closed():
    from core.ai.config_impact_analyzer import (
        ConfigImpactAnalyzer, ImpactSeverity)
    a = ConfigImpactAnalyzer.__new__(ConfigImpactAnalyzer)
    assert a._determine_overall_severity([]) == ImpactSeverity.CRITICAL
    assert a._get_severity_score("bogus") == 1.0


def test_continuous_learning_save_failure_not_activated(tmp_path, monkeypatch):
    m = _manager(tmp_path)
    _seed_active(m)
    monkeypatch.setattr(m.version_manager, "_save_versions", lambda: False)
    assert m.version_manager.activate_version("m1", "1") is False
    # 审计字段写入
    monkeypatch.setattr(m.version_manager, "_save_versions", lambda: True)
    task, result = _task_result(0.9, 0.8, samples=500, version="2")
    m._create_new_model_version(task, result)
    active = m.version_manager.get_active_version("m1")
    assert active.version == "2"
    audit = active.metadata["activation"]
    assert audit["previous_version"] == "1"
    assert audit["previous_accuracy"] == pytest.approx(0.6)
