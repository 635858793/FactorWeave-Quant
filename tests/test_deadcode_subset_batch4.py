"""批次4 C 子集回归: 禁用入口/auto_deploy/基线比对/台账。"""
import asyncio
import json
import pathlib
import subprocess
import sys

import pytest


def test_generate_ai_models_entry_disabled():
    proc = subprocess.run(
        [sys.executable, "ai-model-general-scripts/generate_ai_models.py"],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2
    assert "随机合成数据冒充训练" in proc.stderr + proc.stdout
    src = pathlib.Path(
        "ai-model-general-scripts/generate_ai_models.py").read_text()
    assert "synthetic_" in src and "'synthetic': True" in src


def test_master_init_entry_disabled():
    src = pathlib.Path("db/master_init.py").read_text()
    assert "已禁用" in src and "init_database_and_tables" in src
    assert "系统唯一的数据库初始化入口" not in src


def test_auto_training_deploy_defaults_off_and_pickle_closed():
    from core.services.auto_training_pipeline import (
        AutoTrainingConfig, AutoTrainingPipeline)
    config = AutoTrainingConfig()
    assert config.auto_deploy is False
    assert config.allow_unsafe_pickle_deploy is False
    pipeline = object.__new__(AutoTrainingPipeline)
    with pytest.raises(RuntimeError, match="pickle"):
        asyncio.run(pipeline._deploy_model(object(), "t1", config))


def test_performance_baseline_compare(tmp_path):
    from core.performance_baseline_compare import (
        compare_files, compare_metrics, load_metrics, main, save_baseline)
    baseline = tmp_path / "baseline.json"
    current = tmp_path / "current.json"
    save_baseline(baseline, {"startup_time_ms": 100.0, "memory_mb": 50.0})
    assert load_metrics(baseline)["startup_time_ms"] == 100.0
    save_baseline(current, {"startup_time_ms": 103.0, "memory_mb": 49.0})
    assert compare_files(current, baseline).passed is True
    save_baseline(current, {"startup_time_ms": 120.0})
    result = compare_files(current, baseline)
    assert result.passed is False
    assert result.regressions and result.missing == ["memory_mb"]
    # CLI exit code
    assert main(["--baseline", str(baseline),
                 "--current", str(current)]) == 1
    assert main(["--baseline", str(baseline), "--current", str(current),
                 "--update"]) == 0
    assert main(["--baseline", str(baseline),
                 "--current", str(current)]) == 0
    # higher-is-better 方向
    r = compare_metrics({"score": 90.0}, {"score": 100.0},
                        higher_is_better=["score"])
    assert r.regressions
    with pytest.raises(ValueError):
        compare_metrics({"x": float("nan")}, {"x": 1.0})


def test_ledger_huobi_corrected():
    ledger = pathlib.Path("docs/dead-code-ledger.md").read_text()
    assert "已恢复 a8a77ce" in ledger
    assert "[已删] plugins.data_sources.crypto.huobi_plugin" not in ledger
    assert pathlib.Path(
        "plugins/data_sources/crypto/huobi_plugin.py").exists()
