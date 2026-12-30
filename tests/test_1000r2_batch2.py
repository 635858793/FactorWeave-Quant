"""1000轮2批次2回归: 下载假完成/明文链/未接入冒充/市场推断。"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(p):
    return open(os.path.join(ROOT, p), encoding='utf-8').read()


def test_download_save_result_checked():
    src = _src('core/importdata/import_execution_engine.py')
    assert '_saved = self._save_kdata_to_database' in src
    assert '落盘失败' in src and 'db_writer_thread.stop' in src


def test_encrypt_fail_closed():
    src = _src('core/services/security_service.py')
    assert 'FAIL-OPEN' not in src
    assert '拒绝明文透传' in src


def test_deployment_redact_all_sections():
    from deployment.production_config import ProductionConfig
    cfg = ProductionConfig()
    cfg.monitoring.alert_webhook_url = 'https://example.invalid/hook?token=x'
    out = cfg.get_complete_config()
    assert out['monitoring']['alert_webhook_url'] == '***REDACTED***'


def test_level2_wenhua_not_connected_honest():
    assert "'level2': False" in _src(
        'plugins/data_sources/stock/level2_realtime_plugin.py')
    wenhua = _src('plugins/data_sources/futures/wenhua_plugin.py')
    assert '"production_ready": False' in wenhua


def test_sina_market_single_source():
    src = _src('plugins/data_sources/stock/sina_plugin.py')
    assert 'infer_market' in src
    from core.quant_rules import infer_market
    assert infer_market('900001') == 'SH'
    assert infer_market('920001') == 'BJ'
    assert infer_market('123456') is None


def test_eastmoney_bj_segment():
    assert 'm:0+t:81' in _src('plugins/data_sources/stock/eastmoney_plugin.py')


def test_gitignore_credential_gaps():
    gi = _src('.gitignore')
    for pat in ('config/external_alerts/', '.env.*', '**/*.pem', 'backups/'):
        assert pat in gi
