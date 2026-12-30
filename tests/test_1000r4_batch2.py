"""第四轮1000批次2-3: 毛收益/样本内标注、权重对齐、面板编造指标清理。"""
import pathlib
ROOT = pathlib.Path(__file__).parent.parent
def src(p): return (ROOT / p).read_text(encoding='utf-8')

def test_walk_forward_gross_and_in_sample():
    s = src('core/services/model_training_service.py')
    assert "'basis': 'gross'" in s and "'costs_included': False" in s
    assert "evaluation_scope = 'in_sample'" in s

def test_optimization_in_sample_and_param_ranges():
    s = src('core/services/strategy_service.py')
    assert "'evaluation_scope': 'in_sample'" in s and "'oos_validated': False" in s
    assert "opt_params.get('param_ranges')" in s
    assert 'task.best_params' not in s and 'task.iteration_history' not in s

def test_explainability_weight_alignment():
    s = src('core/services/ai_explainability_service.py')
    assert '_cat_counts' in s
    assert 'contribution_score * f.weight' not in s

def test_ai_selector_degraded():
    s = src('api_server.py')
    assert '"model_trained": False' in s

def test_performance_panel_no_fabricated():
    s = src('gui/widgets/intelligent_model_selection/performance_panel.py')
    assert '95 + ' not in s and "accuracy'] * 0.95" not in s
    assert '未接入' in s

def test_unified_quality_no_fabricated():
    s = src('gui/widgets/performance/unified_performance_widget.py')
    assert "* 0.95" not in s and "* 0.97" not in s and "* 0.90" not in s
    assert "quality_metrics['uniqueness'] = utilization" not in s
