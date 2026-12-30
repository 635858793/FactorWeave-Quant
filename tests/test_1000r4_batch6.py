"""批次6: 面板编造清理与多因子权重schema。"""
from core.services.ai_explainability_service import AIExplainabilityService


def test_explainability_accepts_caller_schema():
    svc = object.__new__(AIExplainabilityService)
    factors = svc._extract_factors(
        {'indicators': {'RSI': 60, 'MACD': 0.5},
         'fundamentals': {'PE_RATIO': 15, 'ROE': 0.2}}, {})
    assert 'RSI' in factors and 'PE_RATIO' in factors and 'ROE' in factors
    assert 'VOLUME' not in factors  # 无数据不塞0


def test_explainability_non_numeric_no_crash():
    svc = object.__new__(AIExplainabilityService)
    assert svc._normalize_factor_value('SECTOR', '银行') == 0.0


def test_no_fabricated_accuracy_in_results_panel():
    import pathlib
    src = pathlib.Path('gui/widgets/intelligent_model_selection/results_panel.py').read_text()
    assert '85.2%' not in src
    src2 = pathlib.Path('core/real_data_provider.py').read_text()
    assert 'from ..plugin_types' not in src2
