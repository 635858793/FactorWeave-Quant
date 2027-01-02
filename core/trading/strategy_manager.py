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

    @staticmethod
    def _norm_strategy_id(value):
        """strategy_id 规范化(iter223):须 str 且 strip 非空,
        ' s1 ' 与 's1' 同一身份;非 str 返回 None(坏行)。"""
        if not isinstance(value, str) or not value.strip():
            return None
        return value.strip()

    @staticmethod
    def _norm_owner_id(value):
        """owner_id 规范化:None→''(本地),str→strip;
        非 str(int 123 等)返回 None 表示类型非法坏行,
        不得与 '123' 静默不等绕过重复互核。"""
        if value is None:
            return ''
        if not isinstance(value, str):
            return None
        return value.strip()

    def _duplicate_strategy_conflict(self, strategy_service, strategy_id,
                                     owner_id) -> bool:
        """同 owner 同 id 多行身份冲突互核(缓存命中/miss 同等执行):
        单行查询取到 enabled 不得掩盖新增 disabled 冲突行。
        列表不可用/形态无效同样 fail-closed。无列表接口的旧服务
        保持原契约(仅单行复核)。"""
        _list_fn = getattr(strategy_service, 'get_all_strategy_configs', None)
        if not callable(_list_fn):
            return False
        try:
            _all = _list_fn()
        except Exception as _le:
            self.last_strategy_error = f'strategy_list_unavailable:{_le}'
            return True
        if _all is None:
            # 列表接口存在却返回 None=不可用,fail-closed(空列表才无冲突)
            self.last_strategy_error = 'strategy_list_unavailable:None'
            return True
        if isinstance(_all, (dict, str, bytes)) or not hasattr(_all, '__iter__'):
            self.last_strategy_error = 'strategy_list_invalid'
            return True
        _qid = self._norm_strategy_id(strategy_id)
        _qowner = self._norm_owner_id(owner_id)
        if _qid is None or _qowner is None:
            self.last_strategy_error = 'strategy_identity_invalid'
            return True
        _matches = []
        _bad_matches = 0
        for _c in _all:
            _raw_id = getattr(_c, 'strategy_id', None)
            _rid = self._norm_strategy_id(_raw_id)
            _id_bad = _rid is None and _raw_id is not None \
                and str(_raw_id).strip() == _qid
            if _rid != _qid and not _id_bad:
                continue
            _meta_raw = getattr(_c, 'metadata', None)
            if _meta_raw is not None \
                    and not isinstance(_meta_raw, dict):
                # metadata 坏行 owner 不可核:同 id 按冲突候选
                _matches.append(_c); _bad_matches += 1
                continue
            _m = _meta_raw if isinstance(_meta_raw, dict) else {}
            _raw_owner = _m.get('owner_id')
            _rowner = self._norm_owner_id(_raw_owner)
            if _rowner is None:
                # owner 非 str:字符串化与查询 owner 相同即坏行
                # 冲突候选(enabled '123' + disabled 123 不交付)
                if str(_raw_owner).strip() == _qowner:
                    _matches.append(_c); _bad_matches += 1
                continue
            if _rowner != _qowner:
                continue
            _matches.append(_c)
            if _id_bad:
                _bad_matches += 1
        if len(_matches) > 1 or _bad_matches:
            self.last_strategy_error = 'duplicate_strategy_id'
            self.last_conflicts = [str(strategy_id)]
            logger.error(f"策略身份冲突多行拒绝交付: {strategy_id}")
            return True
        return False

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
        # 查询身份规范化(iter223):id/owner strip,非 str 拒绝,
        # 空白别名不得绕重复互核/缓存键串扰
        _qid = self._norm_strategy_id(strategy_id)
        _qowner = self._norm_owner_id(owner_id)
        if _qid is None or _qowner is None:
            self.last_error = 'strategy_identity_invalid'
            self.last_strategy_error = 'strategy_identity_invalid'
            self.last_degraded = 'strategy_identity_invalid'
            return None
        strategy_id, owner_id = _qid, _qowner
        _ck = (owner_id, strategy_id)  # 缓存键含租户, 防跨租户串扰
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
                    # 缓存命中同等复核重复行冲突:新增 disabled 冲突行
                    # 不得被60s缓存掩盖继续交付 enabled
                    if self._duplicate_strategy_conflict(
                            _svc, strategy_id, owner_id):
                        del self._strategy_cache[_ck]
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
                        if _cfg and (self._norm_strategy_id(
                                         getattr(_cfg, 'strategy_id', None))
                                     != strategy_id
                                     or self._norm_owner_id(
                                         (_cfg.metadata or {}).get('owner_id'))
                                     != owner_id):
                            del self._strategy_cache[_ck]
                            self.last_strategy_error = 'strategy_identity_mismatch'
                            return None
                        if _cfg and (not isinstance(
                                getattr(_cfg, 'plugin_type', None), str)
                                or not _cfg.plugin_type.strip()):
                            del self._strategy_cache[_ck]
                            self.last_strategy_error = 'strategy_plugin_type_invalid'
                            self.last_degraded = 'strategy_plugin_type_invalid'
                            return None
                        if not _cfg or not strict_bool(getattr(_cfg, 'enabled', False)):
                            del self._strategy_cache[_ck]
                            if not _cfg:
                                return None
                            _strat = Strategy(
                                strategy_id=strategy_id,
                                name=strategy_id,
                                plugin_type=_cfg.plugin_type.strip(),
                                default_account_id=(_cfg.metadata or {}).get('default_account_id'),
                                metadata=__import__('copy').deepcopy(_cfg.metadata or {}),
                                enabled=False,
                                owner_id=self._norm_owner_id(
                                    (_cfg.metadata or {}).get('owner_id'))
                                if (_cfg.metadata or {}).get('owner_id') is not None else None)
                            import copy as _copy
                            return _copy.deepcopy(_strat)
                        _strat.enabled = True
                        _strat.default_account_id = (_cfg.metadata or {}).get('default_account_id')
                        _strat.plugin_type = _cfg.plugin_type.strip()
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
            # 单行查询取到 enabled 不得交付,fail-closed(与缓存命中同口径)
            if self._duplicate_strategy_conflict(
                    strategy_service, strategy_id, owner_id):
                with self._cache_lock:
                    self._strategy_cache.pop(_ck, None)
                return None
            if getattr(strategy_config, 'metadata', None) is not None \
                    and not isinstance(strategy_config.metadata, dict):
                self.last_strategy_error = 'strategy_metadata_not_dict'
                logger.error(f"策略metadata非dict拒绝: {strategy_id}")
                return None
            if self._norm_strategy_id(
                    getattr(strategy_config, 'strategy_id', None)) != strategy_id or \
                    self._norm_owner_id(
                        (strategy_config.metadata or {}).get('owner_id')) != owner_id:
                self.last_strategy_error = 'strategy_identity_mismatch'
                logger.error(f"策略身份不符拒绝缓存: 请求{strategy_id}/{owner_id} 返回{getattr(strategy_config,'strategy_id',None)}")
                return None
            if not isinstance(getattr(strategy_config, 'plugin_type', None), str) \
                    or not strategy_config.plugin_type.strip():
                self.last_strategy_error = 'strategy_plugin_type_invalid'
                self.last_degraded = 'strategy_plugin_type_invalid'
                logger.error(f"策略plugin_type非法拒绝: {strategy_id}")
                return None

            # 创建 Strategy 对象(身份交付规范化值)
            _meta_cfg = strategy_config.metadata or {}
            strategy = Strategy(
                strategy_id=strategy_id,
                name=strategy_id,  # 使用 strategy_id 作为名称
                plugin_type=strategy_config.plugin_type.strip(),
                default_account_id=_meta_cfg.get('default_account_id'),
                metadata=__import__('copy').deepcopy(_meta_cfg),
                enabled=strict_bool(getattr(strategy_config, 'enabled', False)),
                owner_id=(self._norm_owner_id(_meta_cfg.get('owner_id'))
                          if _meta_cfg.get('owner_id') is not None else None)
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
        _qowner = self._norm_owner_id(owner_id)
        if _qowner is None:
            self.last_error = 'strategy_identity_invalid'
            self.last_degraded = 'strategy_identity_invalid'
            return {}
        owner_id = _qowner
        strategy_service = self._get_strategy_service()
        if not strategy_service:
            self.last_error = 'StrategyService不可用'
            self.last_degraded = 'strategy_service_unavailable'
            logger.debug("StrategyService 不可用，无法获取策略列表")
            return {}

        try:
            strategy_configs = strategy_service.get_all_strategy_configs()
            if strategy_configs is None or isinstance(
                    strategy_configs, (dict, str, bytes)) \
                    or not hasattr(strategy_configs, '__iter__'):
                self.last_error = 'strategy_list_invalid'
                self.last_degraded = 'strategy_list_invalid'
                self.last_skipped = 0
                self.last_conflicts = []
                return {}
            strategies = {}

            # 两遍分组(iter223):id/owner strip+类型严检,
            # 非 str 坏行计冲突/跳过披露;单条坏行(缺
            # plugin_type 等)逐行隔离跳过计数,好行交付,
            # degraded 披露,不拖死全表
            _skipped = 0
            _conflicts = []
            _candidates = {}
            _bad_ids = set()
            for config in strategy_configs:
                _raw_sid = getattr(config, 'strategy_id', None)
                _sid = self._norm_strategy_id(_raw_sid)
                _meta_raw = getattr(config, 'metadata', None)
                if _meta_raw is not None \
                        and not isinstance(_meta_raw, dict):
                    _skipped += 1
                    if _sid:
                        _bad_ids.add(_sid)
                    continue  # 单条坏配置隔离,不拖死全表
                _meta = _meta_raw if isinstance(_meta_raw, dict) else {}
                _raw_owner = _meta.get('owner_id')
                _rowner = self._norm_owner_id(_raw_owner)
                if _rowner is None:
                    if str(_raw_owner).strip() == owner_id:
                        _skipped += 1
                        if _sid:
                            _bad_ids.add(_sid)
                    continue  # 非 str owner 坏行不交付任何租户
                if _rowner != owner_id:
                    continue  # 只列本租户/本地策略, 不跨租户枚举
                if _sid is None:
                    _skipped += 1
                    if _raw_sid is not None and str(_raw_sid).strip():
                        _bad_ids.add(str(_raw_sid).strip())
                    continue
                _candidates.setdefault(_sid, []).append((config, _meta))
            for _sid, _rows in _candidates.items():
                if len(_rows) > 1 or _sid in _bad_ids:
                    # 同 owner 重复/坏行同 id 身份冲突 fail-closed:
                    # enabled+disabled 双行不得交付 enabled,
                    # 缓存同步清除
                    _skipped += len(_rows)
                    _conflicts.append(_sid)
                    with self._cache_lock:
                        self._strategy_cache.pop((owner_id, _sid), None)
                    continue
                config, _meta = _rows[0]
                try:
                    if not isinstance(
                            getattr(config, 'plugin_type', None), str) \
                            or not config.plugin_type.strip():
                        raise ValueError('plugin_type非法/缺失')
                    strategy = Strategy(
                        strategy_id=_sid,
                        name=_sid,
                        plugin_type=config.plugin_type.strip(),
                        default_account_id=_meta.get('default_account_id'),
                        metadata=__import__('copy').deepcopy(_meta),
                        enabled=strict_bool(
                            getattr(config, 'enabled', False)),
                        owner_id=(self._norm_owner_id(
                            _meta.get('owner_id'))
                            if _meta.get('owner_id') is not None else None)
                    )
                except Exception:
                    _skipped += 1  # 逐行隔离:坏行跳过,好行交付
                    continue
                strategies[_sid] = strategy
                with self._cache_lock:
                    self._strategy_cache[(owner_id, _sid)] = (__import__('copy').deepcopy(strategy), time.time())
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
                (f'跳过{_skipped}条坏配置' if _skipped else None))
            logger.debug(f"成功获取 {len(strategies)} 个策略")
            return strategies

        except Exception as e:
            self.last_error = str(e)
            self.last_degraded = f'strategy_list_failed:{type(e).__name__}'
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
