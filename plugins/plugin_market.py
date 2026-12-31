from loguru import logger
"""
FactorWeave-Quant  插件市场系统

提供插件发现、下载、安装、评分、更新等完整的插件生态功能。
"""

import os
import sys
import json
import requests
import zipfile
import shutil
import hashlib
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime
from dataclasses import dataclass, asdict
from PyQt5.QtCore import QThread, pyqtSignal, QObject
from PyQt5.QtWidgets import QApplication
from pathlib import Path
from urllib.parse import quote as _urlquote
from core.cache_freshness import is_fresh_age

# 添加项目根目录到Python路径，确保可以导入plugins包
current_dir = Path(__file__).parent
project_root = current_dir.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# R240-P0: CWE-918 SSRF 防御接入 (L323 download_url 远端可控)
try:
    from core.security.url_validator import SSRFBlockedError, assert_safe_url as _uv_assert
except Exception as _ssrf_import_error:  # fail-closed: 校验器不可用时拒绝下载, 旧版放行=SSRF
    class SSRFBlockedError(Exception): pass
    def _uv_assert(url, **kw):
        raise SSRFBlockedError(f"SSRF校验器不可用,拒绝下载: {_ssrf_import_error}")


def _assert_download_url_safe(url: str) -> bool:
    """插件下载 URL 安全校验 (R240-P0, plugin_market.py:323 sink 接入)

    download_url 来自远端插件市场 API 响应 (攻击者可注册恶意插件指向内网),
    使用 strict 模式全黑名单 + DNS 二次校验 (fail-closed).
    """
    _uv_assert(url, dns_resolve=True, mode="strict")
    return True

# 定义基础类型，以防导入失败
logger = logger

# 尝试导入插件接口
PluginMetadata = None
PluginType = None
PluginCategory = None

try:
    # 直接使用绝对导入
    from plugins.plugin_interface import PluginMetadata, PluginType, PluginCategory
    logger.info("成功通过绝对导入加载插件接口")
except ImportError:
    try:
        # 尝试使用相对导入
        from .plugin_interface import PluginMetadata, PluginType, PluginCategory
        logger.info("成功通过相对导入加载插件接口")
    except ImportError:
        try:
            # 尝试使用项目根目录路径
            sys.path.append(str(project_root))
            from plugins.plugin_interface import PluginMetadata, PluginType, PluginCategory
            logger.info("成功通过项目路径导入加载插件接口")
        except ImportError as e:
            # 如果仍然失败，尝试直接从文件加载
            try:
                import importlib.util
                spec = importlib.util.spec_from_file_location(
                    "plugin_interface",
                    current_dir / "plugin_interface.py"
                )
                if spec and spec.loader:
                    plugin_interface_module = importlib.util.module_from_spec(
                        spec)
                    sys.modules["plugin_interface"] = plugin_interface_module
                    spec.loader.exec_module(plugin_interface_module)
                    PluginMetadata = plugin_interface_module.PluginMetadata
                    PluginType = plugin_interface_module.PluginType
                    PluginCategory = plugin_interface_module.PluginCategory
                    logger.info("成功通过spec导入插件接口")
            except Exception as e2:
                # 如果仍然失败，创建占位类
                logger.error(f"导入插件接口失败: {e} / {e2}")

                # 如果仍然失败，定义基本类型
                class PluginType:
                    """插件类型枚举"""
                    INDICATOR = "indicator"
                    STRATEGY = "strategy"
                    DATA_SOURCE = "data_source"
                    ANALYSIS = "analysis"
                    UI_COMPONENT = "ui_component"
                    EXPORT = "export"
                    NOTIFICATION = "notification"
                    CHART_TOOL = "chart_tool"

                class PluginCategory:
                    """插件分类枚举"""
                    CORE = "core"
                    COMMUNITY = "community"
                    COMMERCIAL = "commercial"
                    EXPERIMENTAL = "experimental"

                class PluginMetadata:
                    """插件元数据占位类"""

                    def __init__(self, **kwargs):
                        for key, value in kwargs.items():
                            setattr(self, key, value)


def _metadata_from_dict(data):
    """plugin.json/API 元数据容错构造: 字符串枚举转换、缺字段默认、未知字段忽略。
    旧版 PluginMetadata(**data) 遇 main_module/sha256 等额外字段或缺字段必崩, 安装链断。"""
    d=dict(data or {})
    for key,enum in (('plugin_type',PluginType),('category',PluginCategory)):
        v=d.get(key)
        if isinstance(v,str) and enum is not None:
            try: d[key]=enum(v)
            except Exception:
                try: d[key]=enum[v.upper()]
                except Exception: d[key]=None
    defaults=dict(name='',version='1.0.0',description='',author='',email='',website='',license='',
                  plugin_type=None,category=None,dependencies=[],min_framework_version='',
                  max_framework_version='',tags=[])
    defaults.update({k:v for k,v in d.items() if k in defaults or k in
                     ('icon_path','documentation_url','support_url','changelog_url')})
    if not defaults['name']: raise ValueError('插件元数据缺少 name')
    try:
        return PluginMetadata(**defaults)
    except TypeError:
        obj=PluginMetadata.__new__(PluginMetadata)
        for k,v in defaults.items(): setattr(obj,k,v)
        return obj

def _sha256_file(path):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()

@dataclass
class PluginInfo:
    """插件信息"""
    metadata: PluginMetadata
    download_url: str = ''
    file_size: int = 0
    download_count: int = 0
    rating: float = 0.0
    rating_count: int = 0
    last_updated: str = ''
    screenshots: List[str] = None
    def __post_init__(self):
        if self.screenshots is None: self.screenshots=[]
        # 迭代121: 服务端 "false" 不得真值冒充已验证/精选
        from core.bool_parsing import strict_bool
        self.verified = strict_bool(self.verified, default=False)
        self.featured = strict_bool(self.featured, default=False)
    readme: str = ''
    changelog: str = ''
    verified: bool = False
    featured: bool = False
    sha256: str = ''  # 市场必须提供, 安装门禁校验

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'PluginInfo':
        data=dict(data); metadata_data=dict(data.pop('metadata',{}) or {})
        metadata=_metadata_from_dict(metadata_data)
        known={f for f in cls.__dataclass_fields__ if f!='metadata'}
        return cls(metadata=metadata, **{k:v for k,v in data.items() if k in known})

class PluginMarketAPI:
    """插件市场API客户端"""

    def __init__(self, base_url: str = "https://api.factorweave-quant.com/plugins"):
        """
        初始化API客户端

        Args:
            base_url: API基础URL
        """
        if not str(base_url).startswith('https://'): raise ValueError('插件市场 API 必须 https')
        self.base_url = str(base_url).rstrip('/')
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'FactorWeave-Quant/2.0 Plugin Market Client'
        })

    def search_plugins(self,
                       query: str = "",
                       category: Optional[PluginCategory] = None,
                       plugin_type: Optional[PluginType] = None,
                       sort_by: str = "popularity",
                       page: int = 1,
                       per_page: int = 20) -> Tuple[List[PluginInfo], int]:
        """
        搜索插件

        Args:
            query: 搜索关键词
            category: 插件分类
            plugin_type: 插件类型
            sort_by: 排序方式 (popularity, rating, updated, name)
            page: 页码
            per_page: 每页数量

        Returns:
            插件列表和总数
        """
        page=page if isinstance(page,int) and not isinstance(page,bool) and page>0 else 1
        per_page=per_page if isinstance(per_page,int) and not isinstance(per_page,bool) and per_page>0 else 20
        params = {'q': str(query)[:200], 'sort': sort_by if sort_by in ('popularity','rating','updated','name') else 'popularity',
                  'page': min(page,10000), 'per_page': min(per_page,100)}

        if category:
            params['category'] = category.value
        if plugin_type:
            params['type'] = plugin_type.value

        try:
            response = self.session.get(f"{self.base_url}/search", params=params, timeout=15, allow_redirects=False)
            response.raise_for_status()

            data = response.json()
            _items=data.get('plugins') if isinstance(data,dict) else None
            if not isinstance(_items,list): raise Exception('插件市场响应格式无效')
            plugins = [PluginInfo.from_dict(item) for item in _items[:100] if isinstance(item,dict)]
            _total=data.get('total')
            return plugins, _total if isinstance(_total,int) and not isinstance(_total,bool) and _total>=0 else len(plugins)

        except requests.RequestException as e:
            raise Exception(f"搜索插件失败: {e}")

    def get_plugin_details(self, plugin_id: str) -> PluginInfo:
        """
        获取插件详情

        Args:
            plugin_id: 插件ID

        Returns:
            插件信息
        """
        try:
            response = self.session.get(f"{self.base_url}/{_urlquote(str(plugin_id),safe="")}", timeout=15, allow_redirects=False)
            response.raise_for_status()

            data = response.json()
            return PluginInfo.from_dict(data)

        except requests.RequestException as e:
            raise Exception(f"获取插件详情失败: {e}")

    def get_featured_plugins(self) -> List[PluginInfo]:
        """
        获取精选插件

        Returns:
            精选插件列表
        """
        try:
            response = self.session.get(f"{self.base_url}/featured", timeout=15, allow_redirects=False)
            response.raise_for_status()

            data = response.json()
            return [PluginInfo.from_dict(item) for item in data['plugins']]

        except requests.RequestException as e:
            raise Exception(f"获取精选插件失败: {e}")

    def get_categories(self) -> List[Dict[str, Any]]:
        """
        获取插件分类

        Returns:
            分类列表
        """
        try:
            response = self.session.get(f"{self.base_url}/categories", timeout=15, allow_redirects=False)
            response.raise_for_status()

            return response.json()['categories']

        except requests.RequestException as e:
            raise Exception(f"获取分类失败: {e}")

    def rate_plugin(self, plugin_id: str, rating: int, review: str = "") -> bool:
        """
        评分插件

        Args:
            plugin_id: 插件ID
            rating: 评分 (1-5)
            review: 评论

        Returns:
            是否成功
        """
        if isinstance(rating,bool) or not (1<=int(rating)<=5): raise ValueError('rating 1-5')
        data = {
            'rating': int(rating),
            'review': review
        }

        try:
            response = self.session.post(f"{self.base_url}/{_urlquote(str(plugin_id),safe="")}/rate", json=data, timeout=15, allow_redirects=False)
            response.raise_for_status()

            return __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool((response.json() or {}).get('success'))

        except requests.RequestException as e:
            raise Exception(f"评分失败: {e}")

    def report_plugin(self, plugin_id: str, reason: str, description: str = "") -> bool:
        """
        举报插件

        Args:
            plugin_id: 插件ID
            reason: 举报原因
            description: 详细描述

        Returns:
            是否成功
        """
        data = {
            'reason': reason,
            'description': description
        }

        try:
            response = self.session.post(f"{self.base_url}/{_urlquote(str(plugin_id),safe="")}/report", json=data, timeout=15, allow_redirects=False)
            response.raise_for_status()

            return __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool((response.json() or {}).get('success'))

        except requests.RequestException as e:
            raise Exception(f"举报失败: {e}")

class PluginDownloader(QThread):
    """插件下载器"""

    progress_updated = pyqtSignal(int)  # 进度更新
    download_completed = pyqtSignal(str)  # 下载完成
    download_failed = pyqtSignal(str)  # 下载失败

    def __init__(self, plugin_info: PluginInfo, download_dir: str):
        """
        初始化下载器

        Args:
            plugin_info: 插件信息
            download_dir: 下载目录
        """
        super().__init__()
        self.plugin_info = plugin_info
        self.download_dir = download_dir
        self.cancelled = False

    def run(self):
        """执行下载"""
        try:
            # 创建下载目录
            os.makedirs(self.download_dir, exist_ok=True)

            # 下载文件
            filename = f"{os.path.basename(str(self.plugin_info.metadata.name))}-{os.path.basename(str(self.plugin_info.metadata.version))}.zip"
            file_path = os.path.join(self.download_dir, filename)

            # R240-P0 + 批次4: SSRF 校验 download_url 且重定向逐跳复检
            # (此前 requests 自动跟随, 公网 URL 可 302 到内网)
            from core.security.url_validator import validate_redirect
            _url = self.plugin_info.download_url
            _assert_download_url_safe(_url)
            response = None
            for _hop in range(6):
                response = requests.get(_url, stream=True, timeout=30,
                                        allow_redirects=False)
                if response.status_code in (301, 302, 303, 307, 308):
                    _loc = response.headers.get('Location', '')
                    _ok, _reason, _url, _ = validate_redirect(
                        _url, _loc, {}, dns_resolve=True, mode="strict")
                    response.close()
                    if not _ok:
                        raise Exception(f"插件下载重定向被 SSRF 防御拦截: {_reason}")
                    continue
                break
            else:
                raise Exception("插件下载重定向次数超限")
            response.raise_for_status()

            total_size = int(response.headers.get('content-length', 0))
            expected_sha=(getattr(self.plugin_info,'sha256','') or '').strip().lower()
            if not expected_sha:
                raise Exception('插件缺少 sha256, 拒绝下载安装(信任门禁)')
            downloaded = 0
            part_path=file_path+'.part'
            with open(part_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if self.cancelled:
                        f.close(); os.path.exists(part_path) and os.remove(part_path); return

                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)
                        if downloaded > 200*1024*1024: raise Exception('plugin download too large')

                        if total_size > 0:
                            progress = int((downloaded / total_size) * 100)
                            self.progress_updated.emit(progress)

            if total_size and downloaded!=total_size: raise Exception(f'下载大小不一致 {downloaded}!={total_size}')
            if _sha256_file(part_path)!=expected_sha:
                os.remove(part_path); raise Exception('插件 sha256 校验失败, 已删除')
            os.replace(part_path,file_path)
            self.download_completed.emit(file_path)

        except Exception as e:
            self.download_failed.emit(str(e))

    def cancel(self):
        """取消下载"""
        self.cancelled = True

class PluginInstaller:
    """插件安装器"""

    def __init__(self, plugins_dir: str):
        """
        初始化安装器

        Args:
            plugins_dir: 插件目录
        """
        self.plugins_dir = plugins_dir

    def _sanitize_plugin_name(self, raw_name: str) -> str:
        """净化插件名 (R238-NEW-P0-CWE-22, 2026-08-01)

        Why: metadata.name 来自 zip 内 plugin.json (攻击者可控), 含 `../../`
             可逃逸 plugins_dir. basename 自动剥离路径段, 再拒绝剩余分隔符.
        Fix: basename 净化 + 拒绝空名/'.'/'..'/残留分隔符 + realpath 校验由调用方执行
        TDD: tests/test_r238_c_plugin_market_cwe22_path_traversal.py

        Args:
            raw_name: 原始插件名 (可能含路径)

        Returns:
            str: 净化后的安全插件名

        Raises:
            Exception: 名称为空 / '.' / '..' / 含残留路径分隔符时
        """
        name = os.path.basename((raw_name or '').replace('\\', '/')).strip()  # R6: Windows 反斜杠在 Linux 也剥离
        if not name or name in ('.', '..') or '/' in name or '\\' in name:
            raise Exception(f"非法插件名称: {raw_name!r} (CWE-22 路径逃逸拦截)")
        return name

    def install_plugin(self, plugin_file: str, expected_sha256: str = None,
                       require_hash: bool = True) -> bool:
        """安装: 哈希门禁 + 暂存解压验证 + 原子替换(失败保留旧版)。"""
        import tempfile
        staging=None; backup=None
        try:
            if require_hash and not expected_sha256:
                raise Exception('缺少 expected_sha256, 拒绝安装(信任门禁)')
            if expected_sha256 and _sha256_file(plugin_file)!=expected_sha256.strip().lower():
                raise Exception('插件 sha256 校验失败')
            if not self._verify_plugin_file(plugin_file):
                raise Exception("插件文件验证失败")
            with zipfile.ZipFile(plugin_file, 'r') as zip_ref:
                metadata = self._read_plugin_metadata(zip_ref)
            plugin_name = self._sanitize_plugin_name(metadata.name)
            os.makedirs(self.plugins_dir, exist_ok=True)
            resolved_plugins_dir = os.path.realpath(self.plugins_dir)
            plugin_dir = os.path.join(self.plugins_dir, plugin_name)
            if not os.path.realpath(plugin_dir).startswith(resolved_plugins_dir + os.sep):
                raise Exception(f"插件目录逃逸拦截: {plugin_dir!r} (CWE-22)")
            staging=tempfile.mkdtemp(prefix=f'.staging-{plugin_name}-',dir=self.plugins_dir)
            from core.security import safe_extract_zip
            safe_extract_zip(plugin_file, staging)
            if not os.path.exists(os.path.join(staging,'plugin.json')):
                raise Exception('暂存验证失败: 缺 plugin.json')
            if not any(f.endswith('.py') for _,_,fs in os.walk(staging) for f in fs):
                raise Exception('暂存验证失败: 缺 .py')
            if os.path.exists(plugin_dir):
                backup=tempfile.mkdtemp(prefix=f'.backup-{plugin_name}-',dir=self.plugins_dir)
                os.rmdir(backup); os.replace(plugin_dir,backup)
            try:
                os.replace(staging,plugin_dir); staging=None
            except Exception:
                if backup and os.path.exists(backup): os.replace(backup,plugin_dir); backup=None
                raise
            if backup and os.path.exists(backup): shutil.rmtree(backup)
            os.remove(plugin_file)
            return True
        except Exception as e:
            logger.error(f"安装插件失败: {e}"); return False
        finally:
            if staging and os.path.exists(staging): shutil.rmtree(staging,ignore_errors=True)

    def uninstall_plugin(self, plugin_name: str) -> bool:
        """
        卸载插件

        Args:
            plugin_name: 插件名称

        Returns:
            是否卸载成功
        """
        try:
            # R240-P1-1 (2026-08-02): CWE-22 净化 — install 已有 _sanitize_plugin_name
            # (L383-403), uninstall 缺失 → 攻击者传 ../../ 可 rmtree 目录外文件
            # (子智能体 A 交叉验证确认: L445 未净化, L448 rmtree)
            plugin_name = self._sanitize_plugin_name(plugin_name)
            plugin_dir = os.path.join(self.plugins_dir, plugin_name)

            if os.path.exists(plugin_dir):
                shutil.rmtree(plugin_dir)
                return True

            return False

        except Exception as e:
            logger.error(f"卸载插件失败: {e}"); return False

    def _verify_plugin_file(self, plugin_file: str) -> bool:
        """
        验证插件文件

        Args:
            plugin_file: 插件文件路径

        Returns:
            是否验证通过
        """
        try:
            # 检查文件是否存在
            if not os.path.exists(plugin_file):
                return False

            # 检查是否为zip文件
            if not zipfile.is_zipfile(plugin_file):
                return False

            # 检查必要文件
            with zipfile.ZipFile(plugin_file, 'r') as zip_ref:
                file_list = zip_ref.namelist()

                # 必须包含plugin.json
                if 'plugin.json' not in file_list:
                    return False

                # 必须包含主模块文件
                has_py_file = any(f.endswith('.py') for f in file_list)
                if not has_py_file:
                    return False

            return True

        except Exception:
            return False

    def _read_plugin_metadata(self, zip_ref: zipfile.ZipFile) -> PluginMetadata:
        """
        读取插件元数据

        Args:
            zip_ref: ZIP文件引用

        Returns:
            插件元数据
        """
        try:
            with zip_ref.open('plugin.json') as f:
                data = json.load(f)
                return _metadata_from_dict(data)

        except Exception as e:
            raise Exception(f"读取插件元数据失败: {e}")

class PluginMarket:
    """插件市场主类"""

    def __init__(self, plugins_dir: str, cache_dir: str):
        """
        初始化插件市场

        Args:
            plugins_dir: 插件目录
            cache_dir: 缓存目录
        """
        self.plugins_dir = plugins_dir
        self.cache_dir = cache_dir
        self.api = PluginMarketAPI()
        self.installer = PluginInstaller(plugins_dir)
        from collections import OrderedDict as _OD
        self.cache = _OD()

        # 创建必要目录
        os.makedirs(plugins_dir, exist_ok=True)
        os.makedirs(cache_dir, exist_ok=True)

    def search_plugins(self, **kwargs) -> Tuple[List[PluginInfo], int]:
        """
        搜索插件

        Args:
            **kwargs: 搜索参数

        Returns:
            插件列表和总数
        """
        cache_key = self._get_cache_key("search", kwargs)

        if cache_key in self.cache:
            cache_data = self.cache[cache_key]
            if self._is_cache_valid(cache_data['timestamp']):
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugins, total = self.api.search_plugins(**kwargs)

        # 空结果不入正缓存,防上游瞬时空响应毒化5分钟
        if not plugins:
            return plugins, total
        import copy as _c
        self.cache[cache_key] = {
            'data': _c.deepcopy((plugins, total)),
            'timestamp': datetime.now()
        }
        while len(self.cache) > 256: self.cache.popitem(last=False)

        return plugins, total

    def get_plugin_details(self, plugin_id: str) -> PluginInfo:
        """
        获取插件详情

        Args:
            plugin_id: 插件ID

        Returns:
            插件信息
        """
        cache_key = self._get_cache_key("details", {"plugin_id": plugin_id})

        if cache_key in self.cache:
            cache_data = self.cache[cache_key]
            if self._is_cache_valid(cache_data['timestamp']):
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugin_info = self.api.get_plugin_details(plugin_id)

        if plugin_info is None:
            return None
        import copy as _c
        self.cache[cache_key] = {
            'data': _c.deepcopy(plugin_info),
            'timestamp': datetime.now()
        }
        while len(self.cache) > 256: self.cache.popitem(last=False)

        return plugin_info

    def get_featured_plugins(self) -> List[PluginInfo]:
        """
        获取精选插件

        Returns:
            精选插件列表
        """
        cache_key = self._get_cache_key("featured", {})

        if cache_key in self.cache:
            cache_data = self.cache[cache_key]
            if self._is_cache_valid(cache_data['timestamp']):
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugins = self.api.get_featured_plugins()
        if not plugins:
            return plugins
        # 缓存结果
        import copy as _c
        self.cache[cache_key] = {
            'data': _c.deepcopy(plugins),
            'timestamp': datetime.now()
        }
        while len(self.cache) > 256: self.cache.popitem(last=False)

        return plugins

    def download_plugin(self, plugin_info: PluginInfo) -> PluginDownloader:
        """
        下载插件

        Args:
            plugin_info: 插件信息

        Returns:
            下载器实例
        """
        download_dir = os.path.join(self.cache_dir, "downloads")
        downloader = PluginDownloader(plugin_info, download_dir)
        return downloader

    def install_plugin(self, plugin_file: str, expected_sha256: str = None, require_hash: bool = True) -> bool:
        """
        安装插件

        Args:
            plugin_file: 插件文件路径

        Returns:
            是否安装成功
        """
        return self.installer.install_plugin(plugin_file, expected_sha256=expected_sha256, require_hash=require_hash)

    def uninstall_plugin(self, plugin_name: str) -> bool:
        """
        卸载插件

        Args:
            plugin_name: 插件名称

        Returns:
            是否卸载成功
        """
        return self.installer.uninstall_plugin(plugin_name)

    def get_installed_plugins(self) -> List[str]:
        """
        获取已安装插件列表

        Returns:
            已安装插件名称列表
        """
        installed = []

        if os.path.exists(self.plugins_dir):
            for item in os.listdir(self.plugins_dir):
            if item.startswith('.'): continue
                plugin_dir = os.path.join(self.plugins_dir, item)
                if os.path.isdir(plugin_dir):
                    # 检查是否有plugin.json文件
                    plugin_json = os.path.join(plugin_dir, 'plugin.json')
                    if os.path.exists(plugin_json):
                        installed.append(item)

        return installed

    def is_plugin_installed(self, plugin_name: str) -> bool:
        """
        检查插件是否已安装

        Args:
            plugin_name: 插件名称

        Returns:
            是否已安装
        """
        return plugin_name in self.get_installed_plugins()

    def clear_cache(self):
        """清理缓存"""
        self.cache.clear()

    def _get_cache_key(self, operation: str, params: Dict[str, Any]) -> str:
        """
        生成缓存键

        Args:
            operation: 操作类型
            params: 参数

        Returns:
            缓存键
        """
        key_data = f"{operation}:{json.dumps(params, sort_keys=True, default=lambda o: getattr(o,'value',str(o)))}"
        return hashlib.md5(key_data.encode(), usedforsecurity=False).hexdigest()

    def _is_cache_valid(self, timestamp: datetime, max_age: int = 300) -> bool:
        """
        检查缓存是否有效

        Args:
            timestamp: 缓存时间戳
            max_age: 最大缓存时间（秒）

        Returns:
            是否有效
        """
        age = (datetime.now() - timestamp).total_seconds()
        return is_fresh_age(age, max_age)
