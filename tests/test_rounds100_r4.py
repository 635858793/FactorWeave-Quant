"""R4 regression guards (source + behavior)."""
import pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
def src(p): return (ROOT/p).read_text(errors='ignore')

def test_r4_formula_pow_rejected():
    assert '_ast.Pow' in src('core/services/realtime_compute_engine.py')
    assert "'**' in formula" in src('gui/widgets/enhanced_ui/level2_data_panel.py')

def test_r4_calculator_times_div():
    s = src('gui/tools/calculator.py')
    assert s.index("replace('×'") < s.index('allowed_chars')

def test_r4_api_no_raw_error():
    s = src('api_server.py')
    assert 'str(e)' not in s and '_json_safe' in s and '_safe_err' in s

def test_r4_json_safe_behavior():
    import importlib.util, math
    # extract helper without importing whole api (heavy)
    ns = {'_math': math}
    code = src('api_server.py').split('def _json_safe')[1].split('\nclass ')[0]
    exec('def _json_safe' + code, ns)
    assert ns['_json_safe']({'a': float('inf'), 'b': [float('nan'), 1.5]}) == {'a': None, 'b': [None, 1.5]}

def test_r4_qmessagebox_migrated():
    import re
    bad = 0
    for p in list((ROOT/'gui').rglob('*.py')) + list((ROOT/'core').rglob('*.py')):
        if '_deprecated' in str(p): continue
        for line in p.read_text(errors='ignore').splitlines():
            if re.search(r'QMessageBox\.(critical|warning)', line) and re.search(r'\{e\}|\{str\(e\)\}|, str\(e\)\)', line):
                bad += 1
    assert bad <= 2, bad

def test_r4_level2_import_re_and_schedule():
    s = src('gui/widgets/enhanced_ui/level2_data_panel.py')
    assert '\nimport re\n' in s and '_schedule' in s and 'isVisible(): QMessageBox.information' in s

def test_r4_conftest_no_mpl_mock():
    s = src('tests/conftest.py')
    assert '_QT_MOCK_MODULES = []' in s
    assert "'gui.widgets.enhanced_ui.order_book_widget'," not in s

def test_r4_docker_static():
    assert 'start-period' in src('Dockerfile.backend')
    assert 'proxy_pass http://backend:8000' in src('nginx/default.conf')
    assert 'service_healthy' in src('docker-compose.yml')
    assert 'lz4==4.0.2+dfsg' not in src('requirements-lock-r3.txt')

def test_r4_level2_slow_marks():
    assert 'pytestmark' in src('tests/test_level2_stress.py')
    assert 'LEVEL2_STRESS_SECONDS' in src('tests/test_level2_stress.py')

def test_r4_announcement_mapping():
    assert 'NOTICE_DATE' in src('core/importdata/import_execution_engine.py')
    assert 'announcement_date' in src('core/services/fundamental_data_manager.py')

def test_r4_distributed_auth_first():
    s = src('distributed_node/api/routes.py')
    assert s.count('Depends(verify_api_key), executor') >= 4
    assert 'get_running_loop' in src('distributed_node/task_executor.py')

def test_r4_dead_code_ledger():
    s = src('docs/dead-code-ledger.md')
    assert '[A]' in s and '[C]' in s

if __name__ == '__main__':
    fns = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for f in fns:
        f(); print('PASS', f.__name__)
    print(f'{len(fns)}/{len(fns)} PASS')
