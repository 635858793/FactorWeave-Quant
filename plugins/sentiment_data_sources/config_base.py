from loguru import logger
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
情绪插件配置基类
提供插件配置的标准接口和管理功能
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict
from typing import Dict, Any, List, Optional, Union
import json
import os
from datetime import datetime

@dataclass
class PluginConfigField:
    """插件配置字段定义"""
    name: str                           # 字段名称
    display_name: str                   # 显示名称
    field_type: str                     # 字段类型：string, number, boolean, select, multiselect
    default_value: Any                  # 默认值
    description: str = ""               # 字段描述
    required: bool = True               # 是否必填
    options: List[str] = field(default_factory=list)  # 选择项（用于select类型）
    min_value: Optional[float] = None   # 最小值（用于number类型）
    max_value: Optional[float] = None   # 最大值（用于number类型）
    validation_regex: Optional[str] = None  # 验证正则表达式
    placeholder: str = ""               # 输入框占位符
    group: str = "基本设置"             # 配置分组

class ConfigurablePlugin(ABC):
    """可配置插件基类"""

    def __init__(self):
        self._config = None
        self._config_file = None

    @abstractmethod
    def get_config_schema(self) -> List[PluginConfigField]:
        """获取配置模式定义"""
        pass

    @abstractmethod
    def get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        pass

    @abstractmethod
    def validate_config(self, config: Dict[str, Any]) -> tuple[bool, str]:
        """验证配置"""
        pass

    def load_config(self, config_file: str = None) -> Dict[str, Any]:
        """加载配置"""
        if config_file:
            self._config_file = config_file

        # 如果没有配置文件，使用默认配置
        if not self._config_file or not os.path.exists(self._config_file):
            self._config = self.get_default_config()
            return __import__('copy').deepcopy(self._config)

        try:
            # 重复键拒绝+解析前限1MB:后值不得翻启用
            from core.strict_json import strict_json_load_file as _sjf221
            file_config = _sjf221(self._config_file, 1024 * 1024)
            if not isinstance(file_config, dict):
                raise ValueError('插件配置顶层须dict')

            default_config = self.get_default_config()
            _unknown=set(file_config)-set(default_config)-{'enabled','load_error','_last_updated'}
            if _unknown:
                raise ValueError(f'未知配置键拒绝假应用: {sorted(_unknown)}')
            if '_last_updated' in file_config and not isinstance(file_config['_last_updated'], str):
                raise ValueError('_last_updated须字符串')
            default_config.update({k:v for k,v in file_config.items() if k!='_last_updated'})
            self._config = default_config

            is_valid, error_msg = self.validate_config(self._config)
            if is_valid:
                self.load_error = None
            if not is_valid:
                # 迭代101: 已保存禁用配置损坏/校验失败不得换默认启用复活
                self._safe_log("warning", f"配置验证失败: {error_msg}，保持禁用")
                self._config = {**self.get_default_config(), 'enabled': False,
                                'load_error': str(error_msg)}
                self.load_error = str(error_msg)

        except Exception as e:
            self._safe_log("warning", f"加载配置文件失败: {e}，保持禁用")
            self._config = {**self.get_default_config(), 'enabled': False,
                            'load_error': str(e)}
            self.load_error = str(e)

        return __import__('copy').deepcopy(self._config)

    def save_config(self, config: Dict[str, Any] = None) -> bool:
        """保存配置(落盘失败回滚内存,不假应用)"""
        if getattr(self,'_config',None) is None:
            self._config = self.get_default_config()
        _prev=__import__('copy').deepcopy(self._config)
        if config is not None:
            if not isinstance(config, dict):
                self._safe_log("error", "配置须dict,拒绝保存")
                return False
            _unknown=set(config)-set(self.get_default_config())-{'enabled','load_error','_last_updated'}
            if _unknown:
                self._safe_log("error", f"未知配置键拒绝假应用: {sorted(_unknown)}")
                return False
            # partial保存合并到现配置再整批校验:缺键不得覆盖全配置丢字段
            _candidate = __import__('copy').deepcopy(self._config)
            _candidate.update(__import__('copy').deepcopy(
                {k: v for k, v in config.items() if k != '_last_updated'}))
            if 'load_error' not in config:
                _candidate.pop('load_error', None)
            try:
                from core.strict_json import reject_nonfinite_values as _rnf
                _rnf(_candidate)
            except ValueError as _e:
                self._safe_log("error", f"配置含非有限值拒绝保存: {_e}")
                return False
            is_valid, error_msg = self.validate_config(_candidate)
            if not is_valid:
                self._safe_log("error", f"配置验证失败: {error_msg}")
                return False
            self._config = _candidate

        if not self._config_file:
            self._config=_prev
            self._safe_log("error", "未设置配置文件路径")
            return False

        try:
            # 确保配置目录存在
            config_dir = os.path.dirname(self._config_file)
            if config_dir and not os.path.exists(config_dir):
                os.makedirs(config_dir, exist_ok=True)

            # 保存配置
            config_to_save = self._config.copy()
            config_to_save['_last_updated'] = datetime.now().isoformat()

            import uuid as _uuid; _tmp = self._config_file + '.' + _uuid.uuid4().hex[:8] + '.tmp'
            with open(_tmp, 'w', encoding='utf-8') as f:
                json.dump(config_to_save, f, indent=2, ensure_ascii=False, allow_nan=False)
            os.replace(_tmp, self._config_file)

            self._safe_log("info", f"配置已保存到: {self._config_file}")
            return True

        except Exception as e:
            self._config=_prev
            self._safe_log("error", f"保存配置失败: {e}")
            return False

    def reset_config(self) -> bool:
        """重置为默认配置(保存失败回滚)"""
        _prev=__import__('copy').deepcopy(self._config)
        self._config = self.get_default_config()
        if not self.save_config():
            self._config=_prev; return False
        return True

    def get_config(self, key: str = None, default: Any = None) -> Any:
        """获取配置值"""
        if self._config is None:
            self.load_config()

        if key is None:
            return __import__('copy').deepcopy(self._config)

        _v = self._config.get(key, default)
        if isinstance(default, bool):
            return __import__('core.bool_parsing',fromlist=['strict_bool']).strict_bool(_v, default=default)  # 字符串false不启用
        return __import__('copy').deepcopy(_v)

    def set_config(self, key: str, value: Any) -> bool:
        """设置配置值:未知键当场拒绝不落盘,拼写不自毒禁用"""
        if key not in set(self.get_default_config()) | {'enabled'}:
            self._safe_log("error", f"未知配置键拒绝假应用: {key}")
            return False
        if self._config is None:
            self.load_config()

        # 副本上校验,通过才落:校验失败不得半应用
        _candidate = __import__('copy').deepcopy(self._config)
        _candidate[key] = __import__('copy').deepcopy(value)
        is_valid, error_msg = self.validate_config(_candidate)
        if not is_valid:
            self._safe_log("error", f"配置更新失败: {error_msg}")
            return False
        _prev=self._config; self._config=_candidate
        if not self.save_config():
            self._config=_prev; return False
        return True

    def is_enabled(self) -> bool:
        """检查插件是否启用:严格解析,缺失/字符串false不复活"""
        _v = self.get_config('enabled', False)
        return _v is True or (isinstance(_v, str) and _v.strip().lower() in ('true', '1', 'yes')) or _v == 1 and not isinstance(_v, bool)

    def set_enabled(self, enabled: bool) -> bool:
        """启用/禁用插件"""
        return self.set_config('enabled', enabled)

    def get_config_ui_schema(self) -> Dict[str, Any]:
        """获取配置UI模式"""
        schema = self.get_config_schema()

        # 按组分类字段
        groups = {}
        for field in schema:
            group_name = field.group
            if group_name not in groups:
                groups[group_name] = []
            groups[group_name].append({
                'name': field.name,
                'displayName': field.display_name,
                'type': field.field_type,
                'defaultValue': field.default_value,
                'description': field.description,
                'required': field.required,
                'options': field.options,
                'minValue': field.min_value,
                'maxValue': field.max_value,
                'validationRegex': field.validation_regex,
                'placeholder': field.placeholder
            })

        return {
            'groups': groups,
            'currentConfig': self.get_config() or {}
        }

    def _safe_log(self, level: str, message: str):
        """安全的日志记录方法"""
        try:
            getattr(logger, level if level in ('debug','info','warning','error') else 'info')(message)
        except Exception:
            # 最后的备用方案，直接打印
            logger.info(f"[{level.upper()}] {message}")

def create_config_file_path(plugin_name: str) -> str:
    """创建配置文件路径(plugin_name白名单+realpath前缀校验,防路径穿越)"""
    import re as _re
    if not isinstance(plugin_name, str) or not _re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', plugin_name):
        raise ValueError(f'非法plugin_name: {plugin_name!r}')
    config_dir = os.path.realpath(os.path.join(
        os.path.dirname(__file__), '..', '..', 'config', 'sentiment_plugins'))
    path = os.path.realpath(os.path.join(config_dir, f"{os.path.basename(plugin_name)}.json"))
    if os.path.commonpath([path, config_dir]) != config_dir:
        raise ValueError(f'配置文件路径越界: {plugin_name!r}')
    return path

def validate_api_key(api_key: str, required_format: str = None) -> tuple[bool, str]:
    """验证API Key格式"""
    if not isinstance(api_key, str) or not api_key.strip():
        return False, "API Key不能为空"

    if len(api_key.strip()) < 10:
        return False, "API Key长度不能少于10个字符"

    if required_format:
        import re
        if not re.match(required_format, api_key):
            return False, f"API Key格式不符合要求: {required_format}"

    return True, "API Key格式正确"

def validate_number_range(value: Union[int, float], min_val: float = None, max_val: float = None) -> tuple[bool, str]:
    """验证数值范围:类型严格,字符串"70"/bool/None 不冒充数值通过。"""
    import math
    import numbers
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        return False, "必须是有效的数值"
    num_value = float(value)
    if not math.isfinite(num_value):
        return False, "必须是有限数值"
    for _bound, _name in ((min_val, 'min'), (max_val, 'max')):
        if _bound is not None and (isinstance(_bound, bool)
                                   or not isinstance(_bound, numbers.Real)
                                   or not math.isfinite(float(_bound))):
            return False, f"{_name}界限非法"
    if min_val is not None and num_value < float(min_val):
        return False, f"值不能小于 {min_val}"
    if max_val is not None and num_value > float(max_val):
        return False, f"值不能大于 {max_val}"
    return True, "数值范围正确"


def validate_str_list(value, *, options=None, allow_empty=False) -> tuple[bool, str]:
    """list[str] 严格校验:字符串不拆字当列表,元素须非空字符串。"""
    if not isinstance(value, list):
        return False, "必须是字符串列表"
    if not value and not allow_empty:
        return False, "不能为空列表"
    if len(value) > 64:
        return False, "列表过长"
    for _v in value:
        if not isinstance(_v, str) or not _v.strip():
            return False, "列表元素必须是非空字符串"
        if options is not None and _v not in options:
            return False, f"无效选项: {_v}"
    if len(set(value)) != len(value):
        return False, "列表元素重复"
    return True, "列表正确"
