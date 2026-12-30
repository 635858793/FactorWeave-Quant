"""R237-A-001 指标元数据行为测试: 真跑 UnifiedIndicatorService._prepare_talib_inputs,
验证 AROON/DEMA/TEMA/NATR 输入列与 timeperiod 参数白名单, 不再读源码字符串。"""
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).parent.parent
TOOL_PATH = ROOT / "tools" / "indicator_metadata_audit.py"


@pytest.fixture(scope="module")
def svc():
    from core.unified_indicator_service import UnifiedIndicatorService
    return UnifiedIndicatorService.__new__(UnifiedIndicatorService)


@pytest.fixture(scope="module")
def df():
    n = 60
    close = np.linspace(10.0, 12.0, n)
    return pd.DataFrame({
        'open': close, 'high': close + 0.5, 'low': close - 0.5,
        'close': close, 'volume': np.full(n, 1000.0)})


@pytest.mark.parametrize('name,expected_inputs,period', [
    ('AROON', {'high', 'low'}, 14),
    ('DEMA', {'close'}, 30),
    ('TEMA', {'close'}, 30),
    ('NATR', {'high', 'low', 'close'}, 14),
])
def test_indicator_inputs_and_timeperiod(svc, df, name, expected_inputs, period):
    inputs = svc._prepare_talib_inputs(df, name, {'timeperiod': period})
    assert expected_inputs <= set(inputs)
    assert inputs['timeperiod'] == period
    for col in expected_inputs:
        assert len(inputs[col]) == len(df)


@pytest.mark.parametrize('name', ['AROON', 'DEMA', 'TEMA', 'NATR'])
def test_indicator_unknown_param_rejected(svc, df, name):
    with pytest.raises(ValueError, match='未知参数'):
        svc._prepare_talib_inputs(df, name, {'bogus_param_xyz': 1})


def test_audit_tool_9_indicators_pass():
    assert TOOL_PATH.exists(), f"工具 {TOOL_PATH} 不存在"
    result = subprocess.run(
        [sys.executable, str(TOOL_PATH),
         "--indicators", "MA,MACD,RSI,KDJ,AD,AROON,DEMA,TEMA,NATR"],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, f"stdout={result.stdout} stderr={result.stderr}"


def test_audit_tool_fail_on_missing():
    result = subprocess.run(
        [sys.executable, str(TOOL_PATH),
         "--indicators", "MA,MACD,RSI,KDJ,AD,DEMA,TEMA,NATR",
         "--fail-on-missing"],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
