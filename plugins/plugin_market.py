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
except Exception as _ssrf_exc:  # fail-closed: 校验器不可用时拒绝下载, 旧版放行=SSRF
    _ssrf_import_error = str(_ssrf_exc)
    class SSRFBlockedError(Exception): pass
    def _uv_assert(url, **kw):
        raise SSRFBlockedError(f"SSRF校验器不可用,拒绝下载: {_ssrf_import_error}")


def _check_response_receipt(data):
    """市场响应回执互核:带success/error/degraded等标记时须receipt_ok,
    success=True带error/degraded不得当正常数据交付。无标记载荷放行。"""
    if isinstance(data, dict) and any(k in data for k in
            ('success', 'ok', 'status', 'error', 'errors', 'degraded', 'partial')):
        from core.bool_parsing import receipt_ok
        if not receipt_ok(data, payload_ok=True):
            raise Exception(f"插件市场响应回执失败/矛盾: { {k: data.get(k) for k in ('success','status','error','degraded','partial') if k in data} }")
    return data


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
    for _sk in ('name','version','description','author','email','website','license','min_framework_version','max_framework_version'):
        if defaults.get(_sk) is not None and not isinstance(defaults[_sk],str):
            raise ValueError(f'插件元数据{_sk}须字符串')
    for _lk in ('dependencies','tags'):
        _lv=defaults.get(_lk)
        if _lv is None: defaults[_lk]=[]
        elif isinstance(_lv,(list,tuple)): defaults[_lk]=__import__('copy').deepcopy(list(_lv))
        else: raise ValueError(f'插件元数据{_lk}须列表')
    if not defaults['name'] or not defaults['name'].strip(): raise ValueError('插件元数据缺少 name')
    defaults['name']=defaults['name'].strip()
    try:
        return PluginMetadata(**defaults)
    except TypeError:
        obj=PluginMetadata.__new__(PluginMetadata)
        for k,v in defaults.items(): setattr(obj,k,v)
        return obj

def _response_json_capped(response, cap=5*1024*1024):
    # 迭代145: 市场响应体上限,服务端灌爆内存防护;mock 无 content 时回退 .json()
    _cl=(getattr(response,'headers',{}) or {}).get('content-length')
    try:
        if _cl is not None and int(_cl)>cap: raise Exception('插件市场响应过大')
    except (TypeError,ValueError): pass
    _content=getattr(response,'content',None)
    if isinstance(_content,(bytes,bytearray)):
        if len(_content)>cap: raise Exception('插件市场响应过大')
        from core.strict_json import strict_json_loads as _sj214
        return _sj214(bytes(_content).decode('utf-8'))
    _text=getattr(response,'text',None)
    if isinstance(_text,str) and _text:
        from core.strict_json import strict_json_loads as _sj214
        return _sj214(_text)
    _parsed=response.json()
    from core.strict_json import reject_nonfinite_values as _rnf214
    return _rnf214(_parsed)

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
        # 迭代145: 市场响应数值/身份校验,坏值不得进对话框格式化崩溃或假展示
        import math as _m, re as _re
        if isinstance(self.rating,bool) or not isinstance(self.rating,(int,float)) or not _m.isfinite(float(self.rating)) or not (0<=float(self.rating)<=5):
            raise ValueError(f'插件 rating 非法: {self.rating!r}')
        self.rating=float(self.rating)
        for _f in ('file_size','download_count','rating_count'):
            _v=getattr(self,_f)
            if isinstance(_v,bool) or not isinstance(_v,int) or _v<0:
                raise ValueError(f'插件 {_f} 非法: {_v!r}')
        _sha=str(self.sha256 or '').strip().lower()
        if _sha and not _re.fullmatch(r'[0-9a-f]{64}',_sha):
            raise ValueError('插件 sha256 格式非法')
        self.sha256=_sha
        if not isinstance(self.download_url,str): raise ValueError('插件 download_url 非字符串')
        if not isinstance(self.screenshots,list): self.screenshots=[]
        self.screenshots=[str(x)[:2000] for x in self.screenshots[:20]]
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

    def _request_json(self, method, path, params=None, json_body=None):
        """钉IP请求市场API(strict):session二次解析=DNS重绑定面;base_url可指向内网亦拦。"""
        from core.security.url_validator import safe_http_request
        from urllib.parse import urlencode as _ue2
        _url = f"{self.base_url}{path}"
        if params:
            _url += '?' + _ue2(params)
        _status, _body = safe_http_request(
            _url, method,
            {'User-Agent': 'FactorWeave-Quant/2.0 Plugin Market Client'},
            json_body, 15, 'strict', 5*1024*1024)
        if _status >= 400:
            raise Exception(f'插件市场HTTP {_status}')
        from core.strict_json import strict_json_loads as _sj214
        return _sj214(_body.decode('utf-8'))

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
        if isinstance(page,bool) or not isinstance(page,int) or not (1<=page<=10000):
            raise ValueError(f'page须1..10000正整数: {page!r}')
        if isinstance(per_page,bool) or not isinstance(per_page,int) or not (1<=per_page<=100):
            raise ValueError(f'per_page须1..100正整数: {per_page!r}')
        if sort_by not in ('popularity','rating','updated','name'):
            raise ValueError(f'sort_by非法: {sort_by!r}')
        if not isinstance(query, str):
            raise ValueError(f'query须字符串: {type(query).__name__}')
        if len(query) > 200:
            raise ValueError(f'query超200字符拒绝静默截断: {len(query)}')
        params = {'q': query, 'sort': sort_by,
                  'page': page, 'per_page': per_page}

        if category:
            params['category'] = category.value
        if plugin_type:
            params['type'] = plugin_type.value

        try:
            data = _check_response_receipt(self._request_json('GET', '/search', params=params))
            _items=data.get('plugins') if isinstance(data,dict) else None
            if not isinstance(_items,list): raise Exception('插件市场响应格式无效')
            plugins=[]; _seen=set(); _dropped=0; _mismatch=0; _dup=0
            _excess=max(0, len(_items)-per_page)
            for item in _items[:per_page]:
                if not isinstance(item,dict): _dropped+=1; continue
                try: _pi=PluginInfo.from_dict(item)
                except Exception: _dropped+=1; continue
                if category is not None and str(getattr(getattr(_pi.metadata,'category',None),'value',getattr(_pi.metadata,'category',None))) != category.value:
                    _mismatch+=1; continue
                if plugin_type is not None and str(getattr(getattr(_pi.metadata,'plugin_type',None),'value',getattr(_pi.metadata,'plugin_type',None))) != plugin_type.value:
                    _mismatch+=1; continue
                _k=(_pi.metadata.name,str(_pi.metadata.version))
                if _k in _seen: _dup+=1; continue
                _seen.add(_k); plugins.append(_pi)
            _total_raw=data.get('total')
            _total_ok=isinstance(_total_raw,int) and not isinstance(_total_raw,bool) and _total_raw>=0
            _total=_total_raw if _total_ok else len(plugins)
            self.last_search_dropped=_dropped
            self.last_search_mismatch=_mismatch
            self.last_search_duplicates=_dup
            self.last_search_excess=_excess
            self.last_search_truncated=bool(_excess)
            self.last_search_degraded=bool(_dropped or _mismatch or _dup or _excess or not _total_ok)
            if self.last_search_degraded:
                logger.warning(f"插件市场搜索degraded: dropped={_dropped} mismatch={_mismatch} dup={_dup} excess={_excess} total_ok={_total_ok}")
            return plugins, max(_total,len(plugins))

        except Exception as e:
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
            data = _check_response_receipt(self._request_json('GET', f"/{_urlquote(str(plugin_id),safe='')}"))
            if not isinstance(data,dict): raise Exception('插件详情响应格式无效')
            _info=PluginInfo.from_dict(data)
            if _info.metadata.name!=str(plugin_id):
                raise Exception(f'插件详情身份不符: 请求 {plugin_id!r} 返回 {_info.metadata.name!r}')
            return _info

        except Exception as e:
            raise Exception(f"获取插件详情失败: {e}")

    def get_featured_plugins(self) -> List[PluginInfo]:
        """
        获取精选插件

        Returns:
            精选插件列表
        """
        try:
            data = _check_response_receipt(self._request_json('GET', '/featured'))
            _items=data.get('plugins') if isinstance(data,dict) else None
            if not isinstance(_items,list): raise Exception('精选插件响应格式无效')
            _out=[]; _seen=set(); _drop_f=0
            _excess_f=max(0,len(_items)-100)
            for item in _items[:100]:
                if not isinstance(item,dict): _drop_f+=1; continue
                try: _pi=PluginInfo.from_dict(item)
                except Exception: _drop_f+=1; continue
                if _pi.featured is not True: _drop_f+=1; continue
                _k=(_pi.metadata.name,str(_pi.metadata.version))
                if _k in _seen: _drop_f+=1; continue
                _seen.add(_k); _out.append(_pi)
            self.last_featured_dropped=_drop_f+_excess_f
            self.last_featured_degraded=bool(_drop_f or _excess_f)
            return _out

        except Exception as e:
            raise Exception(f"获取精选插件失败: {e}")

    def get_categories(self) -> List[Dict[str, Any]]:
        """
        获取插件分类

        Returns:
            分类列表
        """
        try:
            data = _check_response_receipt(self._request_json('GET', '/categories'))
            _cats=data.get('categories') if isinstance(data,dict) else None
            if not isinstance(_cats,list): raise Exception('插件分类响应格式无效')
            _out_c=[c for c in _cats[:200] if isinstance(c,dict)]
            self.last_categories_dropped=len(_cats)-len(_out_c)
            self.last_categories_degraded=bool(self.last_categories_dropped)
            return _out_c

        except Exception as e:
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
        if isinstance(rating,bool) or not isinstance(rating,int) or not (1<=rating<=5): raise ValueError('rating须严格int 1-5,拒绝4.9截断')
        data = {
            'rating': int(rating),
            'review': review
        }

        try:
            _data = self._request_json('POST', f"/{_urlquote(str(plugin_id),safe='')}/rate", json_body=data)
            return __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_data) if isinstance(_data,dict) else False

        except Exception as e:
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
            _data = self._request_json('POST', f"/{_urlquote(str(plugin_id),safe='')}/report", json_body=data)
            return __import__('core.bool_parsing',fromlist=['receipt_ok']).receipt_ok(_data) if isinstance(_data,dict) else False

        except Exception as e:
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
            import hashlib as _hl
            _pid = str(getattr(self.plugin_info, 'id', '') or getattr(self.plugin_info.metadata, 'name', ''))
            _tag = _hl.sha256(_pid.encode()).hexdigest()[:12]
            filename = f"{os.path.basename(str(self.plugin_info.metadata.name))}-{os.path.basename(str(self.plugin_info.metadata.version))}-{_tag}.zip"
            file_path = os.path.join(self.download_dir, filename)

            # R240-P0 + 批次4: SSRF 校验 download_url 且重定向逐跳复检
            # (此前 requests 自动跟随, 公网 URL 可 302 到内网)
            from core.security.url_validator import validate_redirect, safe_urlopen
            import urllib.error as _ue
            _url = self.plugin_info.download_url
            _assert_download_url_safe(_url)
            response = None
            for _hop in range(6):
                try:
                    # 钉IP下载(strict):requests二次解析=DNS重绑定面
                    response = safe_urlopen(_url, timeout=30, mode='strict')
                except _ue.HTTPError as _he:
                    if _he.code in (301, 302, 303, 307, 308):
                        _loc = _he.headers.get('Location', '') if _he.headers else ''
                        _ok, _reason, _url, _ = validate_redirect(
                            _url, _loc, {}, dns_resolve=True, mode="strict")
                        if not _ok:
                            raise Exception(f"插件下载重定向被 SSRF 防御拦截: {_reason}")
                        continue
                    raise
                break
            else:
                raise Exception("插件下载重定向次数超限")
            if response.status >= 400:
                response.close()
                raise Exception(f"插件下载HTTP {response.status}")

            try: total_size = int(response.headers.get('content-length', 0))
            except (TypeError,ValueError): total_size = 0
            if total_size<0: total_size=0
            expected_sha=(getattr(self.plugin_info,'sha256','') or '').strip().lower()
            if not expected_sha:
                response.close()
                raise Exception('插件缺少 sha256, 拒绝下载安装(信任门禁)')
            downloaded = 0
            import uuid as _uuid
            part_path=file_path+f'.{_uuid.uuid4().hex}.part'
            self._part_path=part_path; self._response=response
            with open(part_path, 'wb') as f:
                while True:
                    chunk = response.read(8192)
                    if self.cancelled:
                        f.close(); response.close()
                        if os.path.exists(part_path): os.remove(part_path)
                        self._part_path = None
                        self.download_failed.emit('下载已取消')
                        return
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > 200*1024*1024: raise Exception('plugin download too large')
                    if total_size > 0:
                        progress = max(0,min(100,int((downloaded / total_size) * 100)))
                        self.progress_updated.emit(progress)
            response.close()
            if total_size and downloaded!=total_size: raise Exception(f'下载大小不一致 {downloaded}!={total_size}')
            if _sha256_file(part_path)!=expected_sha:
                os.remove(part_path); raise Exception('插件 sha256 校验失败, 已删除')
            os.replace(part_path,file_path); self._part_path=None
            self.download_completed.emit(file_path)

        except Exception as e:
            _pp=getattr(self,'_part_path',None)
            if _pp and os.path.exists(_pp):
                try: os.remove(_pp)
                except OSError: pass
            self.download_failed.emit(str(e))
        finally:
            _r=getattr(self,'_response',None)
            if _r is not None:
                try: _r.close()
                except Exception: pass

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


    @staticmethod
    def _duplicate_members(zip_ref) -> list:
        """重复成员(归一路径后)拒绝:元数据读首个/解压落末个会身份错位。"""
        seen = {}
        dups = []
        for info in zip_ref.infolist():
            name = info.filename.replace('\\', '/')
            parts = [seg for seg in name.split('/') if seg not in ('', '.')]
            norm = '/'.join(parts)
            if norm in seen:
                dups.append(norm)
            else:
                seen[norm] = info
        return dups

    def install_plugin(self, plugin_file: str, expected_sha256: str = None,
                       require_hash: bool = True, expected_name: str = None,
                       expected_version: str = None, delete_source: bool = False) -> bool:
        """安装: 哈希门禁 + 暂存解压验证 + 原子替换(失败保留旧版)。"""
        import tempfile
        staging=None; backup=None
        try:
            # require_hash/delete_source strict_bool:'false'不得真值强转删源/歧义拒绝
            from core.bool_parsing import strict_bool as _sb_pm, is_valid_bool_value as _ivb_pm
            if not _ivb_pm(require_hash) or not _ivb_pm(delete_source):
                raise Exception(f'require_hash/delete_source须布尔: {require_hash!r}/{delete_source!r}')
            require_hash = _sb_pm(require_hash)
            delete_source = _sb_pm(delete_source)
            if require_hash and not expected_sha256:
                raise Exception('缺少 expected_sha256, 拒绝安装(信任门禁)')
            if expected_sha256 and _sha256_file(plugin_file)!=expected_sha256.strip().lower():
                raise Exception('插件 sha256 校验失败')
            if not self._verify_plugin_file(plugin_file):
                raise Exception("插件文件验证失败")
            with zipfile.ZipFile(plugin_file, 'r') as zip_ref:
                metadata = self._read_plugin_metadata(zip_ref)
            plugin_name = self._sanitize_plugin_name(metadata.name)
            if expected_name and plugin_name!=self._sanitize_plugin_name(str(expected_name)):
                raise Exception(f'插件身份不符: 期望 {expected_name!r} 包内 {metadata.name!r}')
            if expected_version and str(metadata.version)!=str(expected_version):
                raise Exception(f'插件版本不符: 期望 {expected_version!r} 包内 {metadata.version!r}')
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
            from core.strict_json import strict_json_load_file as _sjf221
            _staged = _sjf221(os.path.join(staging, 'plugin.json'), 1024 * 1024)
            if not isinstance(_staged, dict) or str(_staged.get('name')) != str(metadata.name) \
                    or str(_staged.get('version')) != str(metadata.version):
                raise Exception('暂存验证失败: 解压后plugin.json身份与包内元数据不一致')
            if os.path.exists(plugin_dir):
                backup=tempfile.mkdtemp(prefix=f'.backup-{plugin_name}-',dir=self.plugins_dir)
                os.rmdir(backup); os.replace(plugin_dir,backup)
            try:
                os.replace(staging,plugin_dir); staging=None
            except Exception:
                if backup and os.path.exists(backup): os.replace(backup,plugin_dir); backup=None
                raise
            self.last_install_warning = None
            if backup and os.path.exists(backup):
                try:
                    shutil.rmtree(backup)
                except Exception as _e:
                    self.last_install_warning = f'backup_cleanup_failed:{_e}'
                    logger.warning(f"插件已安装但备份清理失败: {_e}")
            if delete_source:
                try:
                    os.remove(plugin_file)
                except Exception as _e:
                    self.last_install_warning = f'source_cleanup_failed:{_e}'
                    logger.warning(f"插件已安装但源文件清理失败: {_e}")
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
                if self._duplicate_members(zip_ref):
                    return False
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
            _dups = self._duplicate_members(zip_ref)
            if _dups:
                raise Exception(f'插件包含重复成员,拒绝解析: {_dups}')
            _info=zip_ref.getinfo('plugin.json')
            if _info.file_size>1024*1024:
                raise Exception(f'plugin.json 过大 {_info.file_size} 字节,拒绝解析')
            with zip_ref.open('plugin.json') as f:
                _raw=f.read(1024*1024+1)
                if len(_raw)>1024*1024: raise Exception('plugin.json 过大,拒绝解析')
                from core.strict_json import strict_json_loads as _sj214
                data = _sj214(_raw.decode('utf-8'))
                if not isinstance(data,dict): raise Exception('plugin.json 非对象')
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
        import threading as _th
        self.cache = _OD(); self._cache_lock=_th.RLock()
        # degraded 披露镜像(iter221B):缓存命中回放,不丢失
        self.last_search_degraded = False
        self.last_search_dropped = 0
        self.last_featured_degraded = False
        self.last_featured_dropped = 0
        self.last_cache_hit_degraded = False

        # 创建必要目录
        os.makedirs(plugins_dir, exist_ok=True)
        os.makedirs(cache_dir, exist_ok=True)

    def _disclosure_snapshot(self, prefix):
        """从 API 层快照 degraded/计数披露,随缓存一并存取。"""
        _api = self.api
        return {
            'degraded': bool(getattr(_api, f'last_{prefix}_degraded', False)),
            'dropped': int(getattr(_api, f'last_{prefix}_dropped', 0) or 0),
            'mismatch': int(getattr(_api, f'last_{prefix}_mismatch', 0) or 0),
            'duplicates': int(getattr(_api, f'last_{prefix}_duplicates', 0) or 0),
            'excess': int(getattr(_api, f'last_{prefix}_excess', 0) or 0),
        }

    def _disclosure_restore(self, prefix, snap):
        """回放披露到市场层与 API 层(缓存命中不洗成干净)。"""
        snap = snap or {}
        _degraded = bool(snap.get('degraded'))
        setattr(self, f'last_{prefix}_degraded', _degraded)
        setattr(self, f'last_{prefix}_dropped', int(snap.get('dropped', 0) or 0))
        self.last_cache_hit_degraded = _degraded
        for _k in ('degraded', 'dropped', 'mismatch', 'duplicates', 'excess'):
            if _k in snap:
                setattr(self.api, f'last_{prefix}_{_k}', snap[_k])
        if _degraded:
            logger.warning(f"插件市场{prefix}缓存命中degraded回放: {snap}")

    def search_plugins(self, **kwargs) -> Tuple[List[PluginInfo], int]:
        """
        搜索插件

        Args:
            **kwargs: 搜索参数

        Returns:
            插件列表和总数
        """
        cache_key = self._get_cache_key("search", kwargs)

        with self._cache_lock:
            cache_data = self.cache.get(cache_key)
            if cache_data is not None: self.cache.move_to_end(cache_key)
        if cache_data is not None:
            if self._is_cache_valid(cache_data['timestamp']):
                self._disclosure_restore(
                    'search', cache_data.get('disclosure'))
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugins, total = self.api.search_plugins(**kwargs)
        _snap = self._disclosure_snapshot('search')
        self._disclosure_restore('search', _snap)
        self.last_cache_hit_degraded = False

        # 空结果不入正缓存,防上游瞬时空响应毒化5分钟
        if not plugins:
            return plugins, total
        import copy as _c
        with self._cache_lock:
            self.cache[cache_key] = {'data': _c.deepcopy((plugins, total)),
                                     'timestamp': datetime.now(),
                                     'disclosure': _snap}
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

        with self._cache_lock:
            cache_data = self.cache.get(cache_key)
            if cache_data is not None: self.cache.move_to_end(cache_key)
        if cache_data is not None:
            if self._is_cache_valid(cache_data['timestamp']):
                self.last_cache_hit_degraded = bool(
                    (cache_data.get('disclosure') or {}).get('degraded'))
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugin_info = self.api.get_plugin_details(plugin_id)

        if plugin_info is None:
            return None
        import copy as _c
        with self._cache_lock:
            self.cache[cache_key] = {'data': _c.deepcopy(plugin_info),
                                     'timestamp': datetime.now(),
                                     'disclosure': {'degraded': False,
                                                    'dropped': 0}}
            while len(self.cache) > 256: self.cache.popitem(last=False)

        return plugin_info

    def get_featured_plugins(self) -> List[PluginInfo]:
        """
        获取精选插件

        Returns:
            精选插件列表
        """
        cache_key = self._get_cache_key("featured", {})

        with self._cache_lock:
            cache_data = self.cache.get(cache_key)
            if cache_data is not None: self.cache.move_to_end(cache_key)
        if cache_data is not None:
            if self._is_cache_valid(cache_data['timestamp']):
                self._disclosure_restore(
                    'featured', cache_data.get('disclosure'))
                import copy as _c; return _c.deepcopy(cache_data['data'])

        # 从API获取数据
        plugins = self.api.get_featured_plugins()
        _snap = self._disclosure_snapshot('featured')
        self._disclosure_restore('featured', _snap)
        self.last_cache_hit_degraded = False
        if not plugins:
            return plugins
        # 缓存结果(连同degraded/计数)
        import copy as _c
        with self._cache_lock:
            self.cache[cache_key] = {'data': _c.deepcopy(plugins),
                                     'timestamp': datetime.now(),
                                     'disclosure': _snap}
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

    def install_plugin(self, plugin_file: str, expected_sha256: str = None, require_hash: bool = True, **kw) -> bool:
        """
        安装插件

        Args:
            plugin_file: 插件文件路径

        Returns:
            是否安装成功
        """
        return self.installer.install_plugin(plugin_file, expected_sha256=expected_sha256, require_hash=require_hash, **kw)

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
        installed = []; self.last_installed_bad=[]
        if os.path.exists(self.plugins_dir):
            for item in os.listdir(self.plugins_dir):
                if item.startswith('.'): continue
                plugin_dir = os.path.join(self.plugins_dir, item)
                if os.path.isdir(plugin_dir):
                    plugin_json = os.path.join(plugin_dir, 'plugin.json')
                    if not os.path.exists(plugin_json):
                        continue
                    try:
                        from core.strict_json import strict_json_load_file as _sjf221
                        _meta = _sjf221(plugin_json, 1024 * 1024)
                        _md=_metadata_from_dict(_meta)
                        if _md.name!=item:
                            raise ValueError(f'metadata身份不符:{_md.name}!={item}')
                        if not any(fn.endswith('.py') for _,_,_fs in os.walk(plugin_dir) for fn in _fs):
                            raise ValueError('缺.py模块')
                    except Exception as _e:
                        self.last_installed_bad.append((item,str(_e)))
                        continue  # 坏metadata不算已安装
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
        with self._cache_lock: self.cache.clear()

    def _get_cache_key(self, operation: str, params: Dict[str, Any]) -> str:
        """
        生成缓存键

        Args:
            operation: 操作类型
            params: 参数

        Returns:
            缓存键
        """
        def _tag(o):
            if hasattr(o,'value') and type(o).__module__ != 'builtins':
                return {'__enum__': f"{type(o).__name__}:{o.value}"}
            return {'__obj__': f"{type(o).__name__}:{o}"}
        key_data = f"{getattr(self.api,'base_url','')}:{operation}:{json.dumps(params, sort_keys=True, default=_tag)}"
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
