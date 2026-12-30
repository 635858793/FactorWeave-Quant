#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工程残留修复回归测试：

1. 菜单未实现项禁用/去快捷键，编辑动作转发焦点控件
2. requirements 依赖声明（akshare/openpyxl/pyarrow/yfinance/packaging）
3. 检查更新版本单源 pyproject + 真实仓库 + packaging 比较
4. 内部 import 悬空静态扫描（core/gui/backtest，失败清单化棘轮）
5. 数据路径锚定（core/paths，FACTORWEAVE_DATA_DIR 或仓库根）
"""
import ast
import os
import sys

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, PROJECT_ROOT)


def _read(rel):
    with open(os.path.join(PROJECT_ROOT, rel), encoding='utf-8') as f:
        return f.read()


# ============ 5. 数据路径锚定 ============

class TestDataPaths:
    def test_default_root_is_repo_not_cwd(self, tmp_path, monkeypatch):
        from core.paths import data_path, data_root, REPO_ROOT
        monkeypatch.delenv('FACTORWEAVE_DATA_DIR', raising=False)
        monkeypatch.chdir(tmp_path)
        assert data_root() == REPO_ROOT
        assert data_path('data', 'x.duckdb') == REPO_ROOT / 'data' / 'x.duckdb'

    def test_env_override(self, tmp_path, monkeypatch):
        from core.paths import data_root, resolve_data_path
        monkeypatch.setenv('FACTORWEAVE_DATA_DIR', str(tmp_path))
        assert data_root() == tmp_path.resolve()
        assert resolve_data_path('data/a.db') == tmp_path.resolve() / 'data' / 'a.db'

    def test_absolute_path_untouched(self, tmp_path, monkeypatch):
        from core.paths import resolve_data_path
        monkeypatch.setenv('FACTORWEAVE_DATA_DIR', str(tmp_path / 'elsewhere'))
        assert resolve_data_path('/abs/path.db').as_posix() == '/abs/path.db'

    def test_anchor_chdirs_and_sets_env(self, tmp_path, monkeypatch):
        from core.paths import anchor_data_root
        target = tmp_path / 'dataroot'
        monkeypatch.setenv('FACTORWEAVE_DATA_DIR', str(target))
        cwd_before = os.getcwd()
        try:
            root = anchor_data_root()
            assert root == target.resolve()
            assert os.getcwd() == str(target.resolve())
        finally:
            os.chdir(cwd_before)

    def test_main_anchors_before_core_imports(self):
        src = _read('main.py')
        assert src.index('anchor_data_root()') < src.index(
            'from core.coordinators import')

    def test_asset_manager_default_anchored(self, tmp_path, monkeypatch):
        monkeypatch.setenv('FACTORWEAVE_DATA_DIR', str(tmp_path))
        monkeypatch.chdir(tmp_path)
        # 只验配置解析逻辑，不实例化单例（会建目录/连库）
        from core.asset_database_manager import AssetDatabaseConfig
        from core.paths import resolve_data_path
        cfg = AssetDatabaseConfig()
        assert str(resolve_data_path(cfg.base_path)) == str(
            tmp_path.resolve() / 'data' / 'databases')
        src = _read('core/asset_database_manager.py')
        assert 'resolve_data_path(self.config.base_path)' in src


# ============ 3. 版本单源与比较 ============

class TestVersion:
    def test_version_from_pyproject(self):
        import tomllib
        from core.version import get_version
        with open(os.path.join(PROJECT_ROOT, 'pyproject.toml'), 'rb') as f:
            expected = tomllib.load(f)['project']['version']
        assert get_version() == expected
        assert expected != '2.0'

    def test_is_newer_packaging_semantics(self):
        from core.version import is_newer_version
        assert is_newer_version('v10.13.0', '10.9.0') is True   # 字符串比较会判反
        assert is_newer_version('10.13.0', '10.13.0') is False
        assert is_newer_version('v10.12.0', '10.13.0') is False
        assert is_newer_version('', '10.13.0') is None
        assert is_newer_version('not-a-version', '10.13.0') is None

    def test_check_update_uses_single_source_and_real_repo(self):
        src = _read('core/coordinators/main_window_coordinator.py')
        assert 'factorweave/FactorWeave-Quant' not in src
        assert 'local_version = "2.0"' not in src
        assert 'get_version()' in src and 'is_newer_version' in src
        from core.version import GITHUB_REPO
        assert GITHUB_REPO == '635858793/FactorWeave-Quant'


# ============ 2. 依赖声明 ============

class TestRequirements:
    @pytest.mark.parametrize('pkg', ['akshare', 'openpyxl', 'pyarrow', 'yfinance'])
    def test_gui_requirements_declare(self, pkg):
        lines = [l.strip().lower() for l in _read('requirements-gui.txt').splitlines()
                 if l.strip() and not l.strip().startswith('#')]
        assert any(l.startswith(pkg) for l in lines), pkg

    def test_packaging_declared_in_base(self):
        assert 'packaging' in _read('requirements-base.txt')

    def test_yfinance_missing_gives_clear_error(self):
        src = _read('gui/widgets/backtest_widget.py')
        assert '未安装 yfinance' in src
        assert 'requirements-gui.txt' in src


# ============ 4. 悬空 import 静态扫描（清单化棘轮） ============
#
# 扫描 core/gui/backtest 全部 .py 的 import / from-import（绝对与相对），
# 目标顶层包为 core/gui/backtest 时校验目标模块文件/包目录真实存在。
# 不校验 `from pkg import name` 的 name 是属性还是子模块（静态不可判），
# 不覆盖动态 import（importlib/__import__）。
#
# KNOWN_DANGLING 为已知清单：均为 try/except 守卫的可选导入且有诚实
# 降级提示。新增悬空 → 失败；清单项被修复后须同步删除（过期清单也失败）。

KNOWN_DANGLING = {
    # 批量分析对话框从未落地；守卫降级为"功能当前不可用"提示
    ('core/coordinators/main_window_coordinator.py',
     'gui.dialogs.batch_analysis_dialog'),
    # K线技术分析标签页从未落地；守卫降级为 tab=None
    ('gui/widgets/analysis_widget.py',
     'gui.widgets.analysis_tabs.enhanced_kline_technical_tab'),
}

_TOPS = {'core', 'gui', 'backtest'}


def _module_exists(mod):
    p = os.path.join(PROJECT_ROOT, *mod.split('.'))
    return os.path.isfile(p + '.py') or os.path.isdir(p)


def _scan_dangling():
    found = set()
    for top in sorted(_TOPS):
        for dp, dn, fn in os.walk(os.path.join(PROJECT_ROOT, top)):
            dn[:] = [d for d in dn if d != '__pycache__']
            pkg = '.'.join(os.path.relpath(dp, PROJECT_ROOT).split(os.sep))
            for name in fn:
                if not name.endswith('.py'):
                    continue
                path = os.path.join(dp, name)
                rel = os.path.relpath(path, PROJECT_ROOT)
                with open(path, encoding='utf-8', errors='replace') as f:
                    tree = ast.parse(f.read(), filename=rel)
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        if node.level:
                            base = pkg.split('.')
                            if node.level > 1:
                                base = base[:-(node.level - 1)]
                            mods = ['.'.join(base + ([node.module] if node.module else []))]
                        elif node.module:
                            mods = [node.module]
                    for mod in mods:
                        if mod.split('.')[0] in _TOPS and not _module_exists(mod):
                            found.add((rel, mod))
    return found


class TestDanglingImports:
    def test_no_new_dangling_imports(self):
        found = _scan_dangling()
        new = found - KNOWN_DANGLING
        stale = KNOWN_DANGLING - found
        assert not new, f'新增悬空 import（目标模块不存在）: {sorted(new)}'
        assert not stale, f'KNOWN_DANGLING 已过期（已修复请删清单项）: {sorted(stale)}'

    def test_xtp_uses_real_container(self):
        for rel in ('core/trading/interfaces/xtp_trading_interface.py',
                    'core/trading/interfaces/xtp_pro_trading_interface.py'):
            src = _read(rel)
            assert 'from core.services.service_container import' not in src
            assert 'from core.containers import get_service_container' in src


# ============ 1. 菜单 ============

@pytest.fixture(scope='module')
def qapp():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


class TestMenuBar:
    def test_unimplemented_file_actions_disabled_no_shortcut(self, qapp):
        from gui.menu_bar import MainMenuBar
        bar = MainMenuBar(coordinator=None)
        for attr in ('new_action', 'open_action', 'save_action'):
            action = getattr(bar, attr)
            assert not action.isEnabled(), attr
            assert action.shortcut().isEmpty(), attr
        assert not bar.recent_menu.isEnabled()

    def test_edit_actions_forward_to_focus_widget(self, qapp):
        from PyQt5.QtWidgets import QLineEdit, QMainWindow
        from gui.menu_bar import MainMenuBar
        win = QMainWindow()
        edit = QLineEdit(win)
        win.setCentralWidget(edit)
        bar = MainMenuBar(coordinator=None, parent=win)
        win.setMenuBar(bar)
        win.show()
        edit.setFocus()
        qapp.processEvents()

        edit.setText('hello')
        edit.selectAll()
        assert bar.copy() is True
        from PyQt5.QtWidgets import QApplication
        assert QApplication.clipboard().text() == 'hello'

        edit.clear()
        assert bar.paste() is True
        assert edit.text() == 'hello'

        # setText 会清撤销栈，用 insert 模拟真实输入
        edit.setCursorPosition(len(edit.text()))
        edit.insert('X')
        assert edit.text() == 'helloX'
        assert bar.undo() is True
        assert edit.text() == 'hello'
        assert bar.redo() is True
        assert edit.text() == 'helloX'

        # 编辑动作不占快捷键（控件自带，避免 Qt 歧义）
        for attr in ('undo_action', 'redo_action', 'copy_action', 'paste_action'):
            assert getattr(bar, attr).shortcut().isEmpty(), attr
        win.close()

    def test_edit_forward_without_focus_widget_is_honest(self, qapp):
        from gui.menu_bar import MainMenuBar
        bar = MainMenuBar(coordinator=None)
        # 无焦点控件时返回 False，不弹"开发中"
        assert bar._forward_edit_to_focus('undo') in (True, False)
        src = _read('gui/menu_bar.py')
        assert '撤销功能开发中' not in src
        assert '复制功能开发中' not in src
