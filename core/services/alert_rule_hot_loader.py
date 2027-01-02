from loguru import logger
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
告警规则热加载服务

监听数据库变化，自动重新加载告警规则，支持实时更新
"""

import asyncio
import time
import hashlib
from datetime import datetime
from typing import Dict, List, Optional, Callable, Set, Any
from threading import Timer, Event

from .base_service import BaseService
from db.models.alert_config_models import get_alert_config_database, AlertRule



class AlertRuleHotLoader(BaseService):
    """告警规则热加载服务"""

    def __init__(self, check_interval: int = 5):
        """
        初始化热加载服务

        Args:
            check_interval: 检查间隔（秒）
        """
        super().__init__()
        import math as _m
        if isinstance(check_interval,bool) or not isinstance(check_interval,(int,float)) or not _m.isfinite(check_interval) or not (0 < check_interval <= 3600):
            raise ValueError(f"check_interval须有限正数<=3600: {check_interval!r}")
        self.check_interval = float(check_interval)
        self.db = get_alert_config_database()

        # 规则缓存和状态
        self._rules_cache: Dict[int, AlertRule] = {}
        self._rules_hash: Dict[int, str] = {}
        self._last_check_time = time.time()

        # 控制标志
        self._running = False
        self._stop_event = Event()

        # 线程用于定期检查
        self._timer_thread: Optional[Timer] = None

        # 回调函数
        self._update_callbacks: List[Callable[[List[AlertRule]], None]] = []

        logger.info("告警规则热加载服务初始化完成")

    def _do_initialize(self) -> None:
        """初始化服务"""
        try:
            # 加载初始规则
            self._load_initial_rules()
            logger.info("告警规则热加载服务初始化成功")
        except Exception as e:
            logger.error(f" 告警规则热加载服务初始化失败: {e}")
            raise

    def _load_initial_rules(self):
        """加载初始规则"""
        try:
            rules = self.db.load_alert_rules()
            self._update_rules_cache(rules)
            logger.info(f"加载了 {len(rules)} 个告警规则")
        except Exception as e:
            logger.error(f"加载初始规则失败: {e}")
            raise

    @staticmethod
    def _validate_rules(rules):
        """整批校验:须list、id须真int、重复id整批拒绝(不后值覆盖)。"""
        if isinstance(rules, (str, bytes)) or not isinstance(rules, (list, tuple)):
            raise ValueError(f'rules须列表: {type(rules).__name__}')
        if len(rules) > 10000:
            raise ValueError(f'rules超上限10000: {len(rules)}')
        _seen = set()
        for rule in rules:
            _rid = getattr(rule, 'id', None)
            if isinstance(_rid, bool) or not isinstance(_rid, (int, str)) \
                    or (isinstance(_rid, str) and not _rid.strip()):
                raise ValueError(f'规则id须真int/非空str: {_rid!r}')
            _key = str(_rid).strip()
            if _key in _seen:
                raise ValueError(f'重复规则id整批拒绝: {_rid}')
            _seen.add(_key)
        return list(rules)

    def _run_callbacks(self, rules) -> int:
        """逐回调 deepcopy 传参;回执 strict 成功(receipt_ok,None/False/
        'false'/失败dict不算)才计成功。返回失败回调数。"""
        import copy as _copy
        from core.bool_parsing import receipt_ok as _receipt_ok
        _fail = 0
        for callback in list(self._update_callbacks):
            try:
                _receipt = callback(_copy.deepcopy(rules))
                if not _receipt_ok(_receipt):
                    _fail += 1
                    logger.error(f"规则更新回调回执非strict成功,保留旧缓存: {_receipt!r}")
            except Exception as e:
                _fail += 1
                logger.error(f"执行规则更新回调失败,保留旧缓存待重试: {e}")
        return _fail

    def _update_rules_cache(self, rules: List[AlertRule]):
        """更新规则缓存(重复id整批拒绝,不提交)。"""
        rules = self._validate_rules(rules)
        import copy as _copy
        rules = _copy.deepcopy(rules)  # iter224B 活引用不得毒化缓存
        new_cache = {}
        new_hash = {}
        for rule in rules:
            rule_hash = self._calculate_rule_hash(rule)
            new_cache[rule.id] = rule
            new_hash[rule.id] = rule_hash
        self._rules_cache = new_cache
        self._rules_hash = new_hash

    def _calculate_rule_hash(self, rule: AlertRule) -> str:
        """计算规则哈希值"""
        _d = rule.__dict__ if hasattr(rule,'__dict__') else {}
        rule_data = repr(sorted((str(k),repr(v)) for k,v in _d.items()))
        return hashlib.md5(rule_data.encode(), usedforsecurity=False).hexdigest()

    def start(self):
        """启动热加载服务"""
        if getattr(self,'_disposed',False):
            logger.warning("热加载服务已dispose拒绝复活"); return False
        if self._running:
            logger.warning("热加载服务已在运行")
            return

        self._running = True
        self._stop_event.clear()

        # 启动定时器线程
        self._schedule_next_check()

        logger.info(f" 告警规则热加载服务已启动，检查间隔: {self.check_interval}秒")

    def stop(self):
        """停止热加载服务"""
        if not self._running:
            return

        self._running = False
        self._stop_event.set()

        # 停止定时器线程
        if self._timer_thread:
            self._timer_thread.cancel()

        logger.info("告警规则热加载服务已停止")

    def _schedule_next_check(self):
        """调度下一次检查"""
        if self._running and not self._stop_event.is_set():
            self._timer_thread = Timer(self.check_interval, self._check_for_changes)
            self._timer_thread.start()

    def _check_for_changes(self):
        """检查规则变化"""
        if not self._running:
            return

        try:
            # 从数据库加载最新规则(重复id整批拒绝,不回调不提交)
            current_rules = self._validate_rules(self.db.load_alert_rules())

            # 检测变化
            changes = self._detect_changes(current_rules)

            if changes['has_changes']:
                logger.info(f"检测到规则变化: 新增{len(changes['added'])}, 修改{len(changes['modified'])}, 删除{len(changes['deleted'])}")

                # 记录变化
                if changes['added']:
                    for rule in changes['added']:
                        logger.info(f"检测到新增规则: {rule.name}")

                if changes['modified']:
                    for rule in changes['modified']:
                        logger.info(f"检测到修改规则: {rule.name}")

                if changes['deleted']:
                    for rule_id in changes['deleted']:
                        logger.info(f"检测到删除规则: ID {rule_id}")

                # 回调(deepcopy传参)回执全部strict成功后才提交缓存,
                # 失败/None/'false'保留旧哈希下轮重试
                _cb_fail = self._run_callbacks(current_rules)
                self.last_reload_callback_failures = _cb_fail
                if not _cb_fail:
                    self._update_rules_cache(current_rules)
                self._last_check_time = time.time()

        except Exception as e:
            logger.error(f"检查规则变化失败: {e}")
        finally:
            # 调度下一次检查
            self._schedule_next_check()

    def _detect_changes(self, current_rules: List[AlertRule]) -> Dict[str, Any]:
        """检测规则变化(重复id整批拒绝,不后值覆盖)。"""
        current_rules = self._validate_rules(current_rules)
        changes = {
            'has_changes': False,
            'added': [],
            'modified': [],
            'deleted': []
        }

        # 构建当前规则字典
        current_rules_dict = {rule.id: rule for rule in current_rules}
        current_ids = set(current_rules_dict.keys())
        cached_ids = set(self._rules_cache.keys())

        # 检测新增的规则
        added_ids = current_ids - cached_ids
        for rule_id in added_ids:
            changes['added'].append(current_rules_dict[rule_id])
            changes['has_changes'] = True

        # 检测删除的规则
        deleted_ids = cached_ids - current_ids
        for rule_id in deleted_ids:
            changes['deleted'].append(rule_id)
            changes['has_changes'] = True

        # 检测修改的规则
        common_ids = current_ids & cached_ids
        for rule_id in common_ids:
            current_rule = current_rules_dict[rule_id]
            current_hash = self._calculate_rule_hash(current_rule)
            cached_hash = self._rules_hash.get(rule_id)

            if current_hash != cached_hash:
                changes['modified'].append(current_rule)
                changes['has_changes'] = True

        return changes

    def _rule_to_dict(self, rule: AlertRule) -> Dict[str, Any]:
        """将规则对象转换为字典"""
        return {
            'id': rule.id,
            'name': rule.name,
            'rule_type': rule.rule_type,
            'priority': rule.priority,
            'enabled': rule.enabled,
            'description': rule.description,
            'metric_name': rule.metric_name,
            'operator': rule.operator,
            'threshold_value': rule.threshold_value,
            'threshold_unit': rule.threshold_unit,
            'duration': rule.duration,
            'email_notification': rule.email_notification,
            'sms_notification': rule.sms_notification,
            'desktop_notification': rule.desktop_notification,
            'sound_notification': rule.sound_notification,
            'message_template': rule.message_template,
            'created_at': rule.created_at,
            'updated_at': rule.updated_at
        }

    def add_update_callback(self, callback: Callable[[List[AlertRule]], None]):
        """添加规则更新回调函数(iter224B:先callable校验后注册)"""
        if not callable(callback):
            raise TypeError(f'callback须callable: {type(callback).__name__}')
        if callback not in self._update_callbacks:
            self._update_callbacks.append(callback)
            logger.debug(f"添加规则更新回调: {getattr(callback, '__name__', repr(callback))}")

    def remove_update_callback(self, callback: Callable[[List[AlertRule]], None]):
        """移除规则更新回调函数"""
        if callback in self._update_callbacks:
            self._update_callbacks.remove(callback)
            logger.debug(f"移除规则更新回调: {getattr(callback, '__name__', repr(callback))}")

    def get_cached_rules(self) -> List[AlertRule]:
        """获取缓存的规则(副本)"""
        return __import__('copy').deepcopy(list(self._rules_cache.values()))

    def get_rule_by_id(self, rule_id: int) -> Optional[AlertRule]:
        """根据ID获取规则(副本)"""
        _r=self._rules_cache.get(rule_id)
        return __import__('copy').deepcopy(_r) if _r is not None else None

    def force_reload(self) -> bool:
        """强制重新加载规则"""
        if getattr(self,'_disposed',False):
            return False
        try:
            logger.info("强制重新加载告警规则")
            # 重复id整批拒绝:不回调、不提交,保留旧缓存
            rules = self._validate_rules(self.db.load_alert_rules())
            # 回调(deepcopy)回执全部strict成功后才提交缓存
            _cb_fail = self._run_callbacks(rules)
            self.last_reload_callback_failures = _cb_fail
            if _cb_fail:
                logger.error(f"强制重载下游未同步 {_cb_fail} 个回调,保留旧缓存待重试")
                return False
            self._update_rules_cache(rules)
            logger.info(f" 强制重新加载了 {len(rules)} 个告警规则")
            return True
        except Exception as e:
            logger.error(f" 强制重新加载规则失败(保留旧规则): {e}")
            return False

    def get_statistics(self) -> Dict[str, Any]:
        """获取热加载服务统计信息"""
        return {
            'is_running': self._running,
            'check_interval': self.check_interval,
            'rules_count': len(self._rules_cache),
            'last_check_time': self._last_check_time,
            'active_callbacks': len(self._update_callbacks)
        }

    def dispose(self):
        """释放资源"""
        self.stop()
        self._update_callbacks.clear()
        self._rules_cache.clear()
        self._rules_hash.clear()
        super().dispose()


# 全局热加载服务实例
_hot_loader_instance: Optional[AlertRuleHotLoader] = None
import threading as _threading
_hot_loader_lock = _threading.Lock()


def get_alert_rule_hot_loader() -> AlertRuleHotLoader:
    """获取告警规则热加载服务实例"""
    global _hot_loader_instance
    with _hot_loader_lock:
        if _hot_loader_instance is None or getattr(_hot_loader_instance, '_disposed', False):
            _hot_loader_instance = AlertRuleHotLoader()
        return _hot_loader_instance


def initialize_alert_rule_hot_loader(check_interval: int = 5) -> AlertRuleHotLoader:
    """初始化告警规则热加载服务:已存在未初始化真初始化,参数不一致抛错,disposed重建。"""
    global _hot_loader_instance
    import math as _m
    if isinstance(check_interval, bool) or not isinstance(check_interval, (int, float)) \
            or not _m.isfinite(check_interval) or not (0 < check_interval <= 3600):
        raise ValueError(f"check_interval须有限正数<=3600: {check_interval!r}")
    with _hot_loader_lock:
        if _hot_loader_instance is not None and getattr(_hot_loader_instance, '_disposed', False):
            _hot_loader_instance = None  # disposed 不原样返回,重建
        if _hot_loader_instance is None:
            _hot_loader_instance = AlertRuleHotLoader(check_interval)
            _hot_loader_instance.initialize()
        else:
            if float(check_interval) != _hot_loader_instance.check_interval:
                raise ValueError(
                    f"热加载已存在,check_interval={check_interval}与现有"
                    f"{_hot_loader_instance.check_interval}不一致,拒绝静默忽略")
            if not getattr(_hot_loader_instance, '_initialized', False):
                _hot_loader_instance.initialize()  # 先 get 后 initialize 须真初始化
        return _hot_loader_instance
