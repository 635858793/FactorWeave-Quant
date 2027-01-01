#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
策略管理器

作为 StrategyService 的适配器，提供统一的策略管理接口。
主要用于订单执行器中的策略级别账号解析。
"""

from typing import Optional, Dict, Any
from dataclasses import dataclass
import threading
import time
from loguru import logger
from core.bool_parsing import strict_bool


@dataclass
class Strategy:
    """
    策略数据类

    用于订单执行器中获取策略的默认账号信息
    """
    strategy_id: str
    name: str
    plugin_type: str
    default_account_id: Optional[str] = None
    metadata: Dict[str, Any] = None
    enabled: bool = False  # 缺失不得默认启用
    owner_id: Optional[str] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}
        elif not isinstance(self.metadata, dict):
            raise ValueError(
                f'Strategy.metadata须dict,收到{type(self.metadata).__name__}')
        else:
            import copy as _copy_meta
            self.metadata = _copy_meta.deepcopy(self.metadata)  # 活引用隔离
        self.enabled = strict_bool(self.enabled)


class StrategyManager:
    """
    策略管理器

    作为 StrategyService 的适配器，提供统一的策略管理接口。
    主要用于订单执行器中的策略级别账号解析。
    """

    # HVD-239-D-001 修复: 类级默认 _disposed (R235-D 标杆模式, 防御 __new__ 绕过 __init__)
    _disposed = False

    def __init__(self, service_container=None):
        """
        初始化策略管理器

        Args:
            service_container: 服务容器，用于获取 StrategyService
        """
        if getattr(self, '_disposed', False):
            raise RuntimeError('StrategyManager已dispose终态,拒绝重初始化复活')
        # HVD-239-D-001 修复: _disposed 标志 (R78 铁律 #6 幂等短路)
        self._disposed = False
        self.service_container = service_container
        self._strategy_service = None
        self._strategy_cache: Dict[str, Strategy] = {}
        self._cache_lock = threading.RLock()
        self.last_error = None
        self.last_strategy_error = None
        self.last_degraded = None
        self.last_skipped = 0
        self.last_conflicts = []

        logger.info("策略管理器初始化完成")

    def _get_strategy_service(self):
        """
        获取 StrategyService 实例（延迟加载）

        Returns:
            StrategyService: 策略服务实例，如果不可用则返回 None
        """
        if getattr(self, '_disposed', False):
            return None  # dispose后重绑service_container/_strategy_service不复活
        if self._strategy_service is not None:
            return self._strategy_service

        try:
            from core.services.strategy_service import StrategyService

            if self.service_container:
                self._strategy_service = self.service_container.resolve(StrategyService)
                logger.debug("成功从服务容器获取 StrategyService")
            else:
                logger.warning("服务容器不可用，无法获取 StrategyService")

        except ImportError as e:
            logger.warning(f"StrategyService 模块导入失败: {e}")
        except Exception as e:
            logger.warning(f"获取 StrategyService 失败: {e}")

        return self._strategy_service

    def get_strategy(self, strategy_id: str, owner_id: Optional[str] = None) -> Optional[Strategy]:
        """
        获取策略信息

        Args:
            strategy_id: 策略ID

        Returns:
            Strategy: 策略对象，如果不存在则返回 None
        """
        if getattr(self, '_disposed', False):
            self.last_error = 'disposed'
            self.last_strategy_error = 'disposed'
            return None
        _ck = (owner_id or '', strategy_id)  # 缓存键含租户, 防跨租户串扰
        with self._cache_lock:
            _hit = self._strategy_cache.get(_ck)
            if _hit is not None:
                _strat, _ts = _hit if isinstance(_hit, tuple) else (_hit, 0)
                if -60 <= time.time() - _ts < 60:
                    # 禁用/默认账户变更不得被60s缓存掩盖:每次向权威源复核
                    _svc = self._get_strategy_service()
                    if _svc is None:
                        # 权威源不可用:旧enabled快照不得复活禁用策略
                        del self._strategy_cache[_ck]
                        self.last_strategy_error = 'strategy_service_unavailable_cache_rejected'
                        return None
                    if _svc is not None:
                        try:
                            _cfg = _svc.get_strategy_config(
                                strategy_id, owner_id=owner_id or '')
                        except Exception:
                            _cfg = None
                        if _cfg and getattr(_cfg, 'metadata', None) is not None \
                                and not isinstance(_cfg.metadata, dict):
                            del self._strategy_cache[_ck]
                            self.last_strategy_error = 'strategy_metadata_not_dict'
                            return None
                        if _cfg and (getattr(_cfg,'strategy_id',None) != strategy_id
                                     or ((_cfg.metadata or {}).get('owner_id') or '') != (owner_id or '')):
                            del self._strategy_cache[_ck]
                            self.last_strategy_error = 'strategy_identity_mismatch'
                            return None
                        if not _cfg or not strict_bool(getattr(_cfg, 'enabled', False)):
                            del self._strategy_cache[_ck]
                            if not _cfg:
                                return None
                            _strat = Strategy(
                                strategy_id=_cfg.strategy_id,
                                name=_cfg.strategy_id,
                                plugin_type=_cfg.plugin_type,
                                default_account_id=(_cfg.metadata or {}).get('default_account_id'),
                                metadata=__import__('copy').deepcopy(_cfg.metadata or {}),
                                enabled=False,
                                owner_id=(_cfg.metadata or {}).get('owner_id'))
                            import copy as _copy
                            return _copy.deepcopy(_strat)
                        _strat.enabled = True
                        _strat.default_account_id = (_cfg.metadata or {}).get('default_account_id')
                        _strat.plugin_type = _cfg.plugin_type
                        _strat.metadata = __import__('copy').deepcopy(_cfg.metadata or {})
                    import copy as _copy
                    return _copy.deepcopy(_strat)  # 活引用隔离
                del self._strategy_cache[_ck]

        strategy_service = self._get_strategy_service()
        if not strategy_service:
            self.last_error = 'StrategyService不可用'
            logger.debug(f"StrategyService 不可用，无法获取策略: {strategy_id}")
            return None

        try:
            # 从 StrategyService 获取策略配置
            # owner 缺省只查本地('')配置, 不任取租户同 id 首个
            strategy_config = strategy_service.get_strategy_config(strategy_id, owner_id=owner_id or '')

            if not strategy_config:
                self.last_error = None
                logger.debug(f"策略配置不存在: {strategy_id}")
                return None
            # 身份冲突互核:同 owner 同 id 多行(enabled+disabled)时
            # 单行查询取到 enabled 不得交付,fail-closed
            _list_fn = getattr(strategy_service, 'get_all_strategy_configs', None)
            if callable(_list_fn):
                try:
                    _all = _list_fn()
                except Exception as _le:
                    self.last_strategy_error = f'strategy_list_unavailable:{_le}'
                    return None
                if _all is not None:
                    if isinstance(_all, dict) or not hasattr(_all, '__iter__'):
                        self.last_strategy_error = 'strategy_list_invalid'
                        return None
                    _matches = []
                    for _c in _all:
                        _m = _c.metadata if isinstance(
                            getattr(_c, 'metadata', None), dict) else {}
                        if getattr(_c, 'strategy_id', None) == strategy_id \
                                and (_m.get('owner_id') or '') == (owner_id or ''):
                            _matches.append(_c)
                    if len(_matches) > 1:
                        self.last_strategy_error = 'duplicate_strategy_id'
                        self.last_conflicts = [str(strategy_id)]
                        with self._cache_lock:
                            self._strategy_cache.pop(_ck, None)
                        logger.error(f"策略身份冲突多行拒绝交付: {strategy_id}")
                        return None
            if getattr(strategy_config, 'metadata', None) is not None \
                    and not isinstance(strategy_config.metadata, dict):
                self.last_strategy_error = 'strategy_metadata_not_dict'
                logger.error(f"策略metadata非dict拒绝: {strategy_id}")
                return None
            if getattr(strategy_config,'strategy_id',None) != strategy_id or \
                    ((strategy_config.metadata or {}).get('owner_id') or '') != (owner_id or ''):
                self.last_strategy_error = 'strategy_identity_mismatch'
                logger.error(f"策略身份不符拒绝缓存: 请求{strategy_id}/{owner_id} 返回{getattr(strategy_config,'strategy_id',None)}")
                return None

            # 创建 Strategy 对象
            strategy = Strategy(
                strategy_id=strategy_config.strategy_id,
                name=strategy_config.strategy_id,  # 使用 strategy_id 作为名称
                plugin_type=strategy_config.plugin_type,
                default_account_id=strategy_config.metadata.get('default_account_id'),
                metadata=__import__('copy').deepcopy(strategy_config.metadata or {}),
                enabled=strict_bool(getattr(strategy_config, 'enabled', False)),
                owner_id=strategy_config.metadata.get('owner_id')
            )

            import copy as _copy
            with self._cache_lock:
                self._strategy_cache[_ck] = (_copy.deepcopy(strategy), time.time())
                while len(self._strategy_cache) > 512:  # 容量上限(迭代109)
                    self._strategy_cache.pop(next(iter(self._strategy_cache)), None)

            logger.debug(f"成功获取策略: {strategy_id}, 默认账号: {strategy.default_account_id}")
            return _copy.deepcopy(strategy)

        except Exception as e:
            self.last_error = str(e)
            self.last_strategy_error = str(e)
            logger.error(f"获取策略信息失败 {strategy_id}: {e}")
            return None

    def clear_cache(self):
        """清除策略缓存"""
        if getattr(self, '_disposed', False):
            return
        with self._cache_lock:
            self._strategy_cache.clear()
        logger.debug("策略缓存已清除")

    def get_all_strategies(self, owner_id: Optional[str] = None) -> Dict[str, Strategy]:
        """
        获取所有策略

        Returns:
            Dict[str, Strategy]: 策略字典，key 为 strategy_id
        """
        if getattr(self, '_disposed', False):
            self.last_error = 'disposed'
            self.last_degraded = 'disposed'
            return {}
        strategy_service = self._get_strategy_service()
        if not strategy_service:
            self.last_error = 'StrategyService不可用'
            logger.debug("StrategyService 不可用，无法获取策略列表")
            return {}

        try:
            strategy_configs = strategy_service.get_all_strategy_configs()
            strategies = {}

            _skipped = 0
            _conflicts = []
            for config in strategy_configs:
                _meta = config.metadata if isinstance(getattr(config,'metadata',None), dict) else {}
                if getattr(config,'metadata',None) is not None and not isinstance(config.metadata, dict):
                    _skipped += 1
                    continue  # 单条坏配置隔离,不拖死全表
                if (_meta.get('owner_id') or '') != (owner_id or ''):
                    continue  # 只列本租户/本地策略, 不跨租户枚举
                _sid = getattr(config, 'strategy_id', None)
                if not _sid or not str(_sid).strip():
                    _skipped += 1
                    continue
                if _sid in strategies or str(_sid) in _conflicts:
                    # 同 owner 重复 strategy_id 身份冲突 fail-closed:
                    # 已交付首条一并撤下(enabled+disabled 双行不得
                    # 交付 enabled),缓存同步清除
                    _skipped += 1
                    if str(_sid) not in _conflicts:
                        _conflicts.append(str(_sid))
                    strategies.pop(_sid, None)
                    with self._cache_lock:
                        self._strategy_cache.pop((owner_id or '', _sid), None)
                    continue
                strategy = Strategy(
                    strategy_id=_sid,
                    name=_sid,
                    plugin_type=config.plugin_type,
                    default_account_id=_meta.get('default_account_id'),
                    metadata=__import__('copy').deepcopy(_meta),
                    enabled=strict_bool(getattr(config, 'enabled', False)),
                    owner_id=_meta.get('owner_id')
                )
                strategies[_sid] = strategy
                with self._cache_lock:
                    self._strategy_cache[(owner_id or '', _sid)] = (__import__('copy').deepcopy(strategy), time.time())
                    while len(self._strategy_cache) > 512:
                        self._strategy_cache.pop(next(iter(self._strategy_cache)), None)

            self.last_skipped = _skipped
            self.last_conflicts = _conflicts
            self.last_degraded = (
                f'duplicate_strategy_id:{",".join(_conflicts)}' if _conflicts
                else (f'skipped_bad_configs:{_skipped}' if _skipped else None))
            self.last_error = (
                f'重复strategy_id身份冲突不交付,跳过{_skipped}条: {_conflicts}'
                if _conflicts else
                (f'跳过{_skipped}条坏配置(metadata非dict)' if _skipped else None))
            logger.debug(f"成功获取 {len(strategies)} 个策略")
            return strategies

        except Exception as e:
            self.last_error = str(e)
            logger.error(f"获取策略列表失败: {e}")
            return {}

    # HVD-239-D-001 修复: 4 链 dispose (R233 §13.4 业务核心 P0 必修 + R78 铁律 #6)
    def dispose(self) -> bool:
        """释放策略管理器资源"""
        if self._disposed:
            return True
        try:
            # 清空策略缓存 (业务数据)
            self._strategy_cache.clear()

            # 解除外部引用
            self._strategy_service = None
            self.service_container = None

            logger.info("策略管理器已释放")
        except Exception as e:
            logger.warning(f"StrategyManager.dispose 失败: {e}", exc_info=True)
            return False
        self._disposed = True
        return True


_strategy_manager_instance: Optional[StrategyManager] = None
import threading as _threading
_strategy_manager_lock = _threading.RLock()


def get_strategy_manager(service_container=None) -> Optional[StrategyManager]:
    """
    获取全局策略管理器实例

    Args:
        service_container: 服务容器，首次调用时需要提供

    Returns:
        StrategyManager: 策略管理器实例，如果未初始化且未提供容器则返回 None
    """
    global _strategy_manager_instance
    with _strategy_manager_lock:
        if _strategy_manager_instance is not None and not getattr(_strategy_manager_instance, '_disposed', False):
            if service_container is not None and getattr(
                    _strategy_manager_instance, 'service_container', None) is not service_container:
                raise RuntimeError(
                    'StrategyManager单例已绑其他容器,拒绝静默串绑;先reset再切换')
            return _strategy_manager_instance
        if _strategy_manager_instance is not None and service_container is None:
            return None  # 已dispose不返死单例
        if service_container is not None:
            _strategy_manager_instance = StrategyManager(service_container)
            logger.info("全局策略管理器实例已创建")
            return _strategy_manager_instance
        logger.warning("策略管理器未初始化且未提供服务容器")
        return None


def reset_strategy_manager():
    """重置全局策略管理器实例"""
    global _strategy_manager_instance
    with _strategy_manager_lock:
        return _reset_strategy_manager_locked()

def _reset_strategy_manager_locked():
    global _strategy_manager_instance
    if _strategy_manager_instance is not None:
        # HVD-241-P1-A: clear_cache() → dispose() (仅清缓存不解引用, 容器注册的
        # StrategyManager 单例泄漏 service_container 等引用, R78 铁律 #6)
        _strategy_manager_instance.dispose()
    _strategy_manager_instance = None
    logger.info("全局策略管理器实例已重置")
