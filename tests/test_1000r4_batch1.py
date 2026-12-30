"""第四轮1000批次1: 完整性查对库/溯源归一收敛/调度策略/死文件孤儿注释。"""
import pathlib
ROOT = pathlib.Path(__file__).parent.parent

def src(p): return (ROOT / p).read_text(encoding='utf-8')

def test_checker_uses_asset_db_not_analytics():
    assert 'factorweave_analytics' not in src('core/services/data_completeness_checker.py')
    assert 'factorweave_analytics' not in src('core/services/service_bootstrap.py')
    assert 'stock_a_data.duckdb' in src('core/services/data_completeness_checker.py')

def test_canonical_aliases_and_case():
    from core.data.source_canonical import canonical_source
    assert canonical_source('level2') == 'data_sources.stock.level2_realtime_plugin'
    assert canonical_source('Tongdaxin') == 'data_sources.stock.tongdaxin_plugin'
    assert canonical_source('tencent') == 'data_sources.stock.tencent_plugin'
    assert canonical_source('unknown_src') == 'unknown_src'

def test_store_entry_canonicalizes():
    assert 'canonical_source' in src('core/asset_database_manager.py')

def test_scheduler_passes_enum_and_task_symbols():
    s = src('core/services/incremental_update_scheduler.py')
    assert "strategy='latest_only',\n                skip_weekends" not in s  # recorder DB 字段字符串除外
    assert 'DownloadStrategy.LATEST_ONLY' in s
    assert 'download_incremental_update_all_data' not in s

def test_gui_no_dead_setter():
    assert 'set_download_strategy' not in src('gui/widgets/enhanced_data_import_widget.py')

def test_no_dead_file_orphan_refs_in_component_state():
    s = src('core/enums/component_state.py')
    assert 'component_registry.py' not in s and 'modern_ui_coordinator.py' not in s
