"""形态渲染回归 (1000轮2批次1: 删自抄假实现 exec, 改测真实模块)。"""
import ast
import inspect
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_pattern_tab_syntax():
    path = os.path.join(ROOT, 'gui/widgets/analysis_tabs/pattern_tab_pro.py')
    tree = ast.parse(open(path, encoding='utf-8').read())
    classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    assert {'AnalysisThread', 'PatternAnalysisTabPro'} <= classes


def test_chart_widget_pattern_dedup_real():
    from gui.widgets.chart_widget import ChartWidget
    src = inspect.getsource(ChartWidget._handle_pattern_signals_display)
    assert '_last_pattern_request_key' in src
    assert 'request_key' in src
    assert hasattr(ChartWidget, '_flush_pattern_signals')


def test_pattern_event_real():
    from core.events import PatternSignalsDisplayEvent
    ev = PatternSignalsDisplayEvent(pattern_name='head_shoulders',
                                    analysis_type='pattern')
    assert ev.pattern_name == 'head_shoulders'
