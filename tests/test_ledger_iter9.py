"""台账迭代9回归: G12假成功清理 + S8远端清单lan_ok校验 + 空DB路径fail-closed。"""
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_remote_server_blocked_reason():
    from gui.dialogs.data_source_plugin_config_dialog import _remote_server_blocked_reason
    assert _remote_server_blocked_reason("127.0.0.1", 7709)  # 回环拦
    assert _remote_server_blocked_reason("169.254.169.254", 80)  # 云元数据拦
    assert _remote_server_blocked_reason("8.8.8.8", 22)  # 敏感端口拦
    assert _remote_server_blocked_reason("localhost", 7709)  # 本地主机名拦
    assert _remote_server_blocked_reason("8.8.8.8", 7709) == ""  # 公网行情端口放行
    assert _remote_server_blocked_reason("192.168.1.10", 7709) == ""  # 内网节点放行(lan_ok)


def test_empty_sqlite_path_fail_closed():
    from core.database.unified_sqlite_access import UnifiedSQLiteAccess
    with pytest.raises(ValueError):
        UnifiedSQLiteAccess("")
    with pytest.raises(ValueError):
        UnifiedSQLiteAccess("   ")


def test_no_timer_fake_network_test():
    src = (ROOT / "gui/widgets/universal_network_config_widget.py").read_text()
    assert "_config_test_finished" not in src
    assert "_proxy_test_finished" not in src
    assert "validate_url" in src and 'mode="lan_ok"' in src


def test_workflow_saved_flag_wording():
    wf = (ROOT / "gui/widgets/strategy_development_workflow.py").read_text()
    dlg = (ROOT / "gui/dialogs/strategy_manager_dialog.py").read_text()
    assert "'saved': False" in wf and "'saved': True" in wf
    assert "workflow_data.get('saved')" in dlg
    assert "尚未保存到文件" in dlg


def test_no_redirect_follow_remote_head():
    src = (ROOT / "gui/dialogs/data_source_plugin_config_dialog.py").read_text()
    assert "allow_redirects=True" not in src
