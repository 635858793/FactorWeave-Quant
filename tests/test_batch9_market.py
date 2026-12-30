import hashlib,json,zipfile
from pathlib import Path
import pytest
def _zip(tmp_path,name='demo',code='x=1\n'):
    z=tmp_path/f'{name}.zip'
    with zipfile.ZipFile(z,'w') as f:
        f.writestr('plugin.json',json.dumps({'name':name,'version':'1','description':'','author':'a','plugin_type':'indicator','category':'indicator','main_module':name}))
        f.writestr(f'{name}.py',code)
    return z,hashlib.sha256(z.read_bytes()).hexdigest()
def test_market_hash_gate_and_staging(tmp_path):
    from plugins.plugin_market import PluginInstaller,PluginInfo
    inst=PluginInstaller(str(tmp_path/'plugins'))
    z,h=_zip(tmp_path)
    assert inst.install_plugin(str(z)) is False  # 无哈希拒绝
    assert inst.install_plugin(str(z),expected_sha256='0'*64) is False
    assert inst.install_plugin(str(z),expected_sha256=h) is True
    assert (tmp_path/'plugins'/'demo'/'demo.py').exists()
    # 坏包不破坏旧版
    bad=tmp_path/'bad.zip'
    with zipfile.ZipFile(bad,'w') as f: f.writestr('plugin.json','not json')
    bh=hashlib.sha256(bad.read_bytes()).hexdigest()
    assert inst.install_plugin(str(bad),expected_sha256=bh) is False
    assert (tmp_path/'plugins'/'demo'/'demo.py').read_text()=='x=1\n'
    info=PluginInfo.from_dict({'metadata':{'name':'n','plugin_type':'indicator','category':'indicator','extra':1},'download_url':'https://x/y.zip','sha256':'ab','unknown':1})
    assert info.metadata.name=='n' and info.sha256=='ab'
def test_version_lock_rollback(tmp_path):
    from core.plugin_version_manager import PluginVersionManager,PluginVersion
    vm=PluginVersionManager(str(tmp_path))
    vm.register_version(PluginVersion('p','1.0.0'));vm.register_version(PluginVersion('p','2.0.0'))
    ok,msg=vm.rollback_version('p');assert ok and vm.get_version('p').version=='1.0.0'
    assert vm.rollback_version('p')[0] is False
def test_hot_reload_instance_and_missing(tmp_path,monkeypatch):
    import sys
    (tmp_path/'hp.py').write_text('class HP:\n v=1\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    from core.plugin_hot_reloader import PluginHotReloader,ReloadStatus
    hr=PluginHotReloader(backup_dir=str(tmp_path/'bk'))
    assert hr.register_plugin('hp','hp','HP')
    r=hr.reload_plugin('hp',force=True);assert r.status==ReloadStatus.SUCCESS
    assert hr._plugins['hp'].instance.v==1
    (tmp_path/'hp.py').unlink();sys.modules.pop('hp',None)
    assert hr.reload_plugin('hp',force=True).status==ReloadStatus.FAILED
def test_sdk_create_build_no_test(tmp_path):
    from plugins.development.plugin_sdk import PluginSDK
    from plugins.plugin_interface import PluginType
    sdk=PluginSDK(str(tmp_path));proj=sdk.create_plugin_project('My Indicator',PluginType.INDICATOR,author='a"b')
    assert sdk.validate_plugin_project(proj)['valid']
    z=sdk.build_plugin(proj);assert Path(z+'.sha256').exists()
    assert sdk.test_plugin(proj)['passed'] is False
