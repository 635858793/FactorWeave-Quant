"""
选股策略抽象基类

定义所有选股策略必须实现的接口，提供统一的选股策略能力。
作者：FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-19
"""

from abc import ABC, abstractmethod
from datetime import datetime, date
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field
from enum import Enum

from loguru import logger
import copy as _copy
import math as _math
import time as _time
from core.cache_freshness import is_fresh_ts

from core.fundamental_data.fundamental_data_base import FundamentalDataBase as FundamentalData
from core.plugin_types import AssetType


class StrategyType(Enum):
    """策略类型"""
    VALUE = "value"
    MOMENTUM = "momentum"
    GROWTH = "growth"
    QUALITY = "quality"
    TECHNICAL = "technical"
    QUANTITATIVE = "quantitative"
    HYBRID = "hybrid"


@dataclass
class SelectionCriteria:
    """选股标准"""
    asset_type: AssetType
    strategy_type: StrategyType
    selection_date: datetime = field(default_factory=datetime.now)
    max_assets: int = 50
    min_score: float = 0.0
    custom_params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            "asset_type": self.asset_type.value,
            "strategy_type": self.strategy_type.value,
            "selection_date": self.selection_date.isoformat(),
            "max_assets": self.max_assets,
            "min_score": self.min_score,
            "custom_params": _copy.deepcopy(self.custom_params)
        }


@dataclass
class SelectionResult:
    """选股结果"""
    asset_type: AssetType
    strategy_type: StrategyType
    selection_date: datetime
    selected_assets: List[str]
    scores: Dict[str, float]
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        for _sym in self.selected_assets:
            if not isinstance(_sym, str) or not _sym.strip():
                raise ValueError(f"selected_assets 含空 symbol: {_sym!r}")
        for _sym, _score in self.scores.items():
            if not isinstance(_sym, str) or not _sym.strip():
                raise ValueError(f"scores 含空 symbol: {_sym!r}")
            if (isinstance(_score, bool) or not isinstance(_score, (int, float))
                    or not _math.isfinite(_score) or not (0 <= _score <= 100)):
                raise ValueError(f"score 域外[0,100]: {_sym}={_score!r}")

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            "asset_type": self.asset_type.value,
            "strategy_type": self.strategy_type.value,
            "selection_date": self.selection_date.isoformat(),
            "selected_assets": list(self.selected_assets),
            "scores": dict(self.scores),
            "metadata": _copy.deepcopy(self.metadata)
        }


class SelectionStrategyBase(ABC):
    """选股策略抽象基类"""

    def __init__(self, asset_type: AssetType, strategy_type: StrategyType):
        self.asset_type = asset_type
        self.strategy_type = strategy_type
        self._fundamental_data_cache: Dict[str, Any] = {}  # symbol -> (data, cached_at)
        self._fundamental_cache_ttl = 7 * 86400  # 基本面接收年龄门

    @abstractmethod
    def calculate_score(self, fundamental_data: FundamentalData) -> float:
        """计算资产评分

        Args:
            fundamental_data: 基本面数据

        Returns:
            float: 评分（0-100）
        """
        pass

    @abstractmethod
    def select_assets(
        self,
        fundamental_data_list: List[FundamentalData],
        criteria: SelectionCriteria
    ) -> SelectionResult:
        """选择资产

        Args:
            fundamental_data_list: 基本面数据列表
            criteria: 选股标准

        Returns:
            SelectionResult: 选股结果
        """
        pass

    @abstractmethod
    def validate_criteria(self, criteria: SelectionCriteria) -> bool:
        """验证选股标准是否有效

        Args:
            criteria: 选股标准

        Returns:
            bool: 是否有效
        """
        if criteria is None: return False
        if isinstance(criteria.max_assets,bool) or not isinstance(criteria.max_assets,int) or criteria.max_assets<=0:
            return False
        if isinstance(criteria.min_score,bool) or not isinstance(criteria.min_score,(int,float)) or not _math.isfinite(criteria.min_score) or not (0<=criteria.min_score<=100):
            return False
        if not isinstance(criteria.custom_params, dict): return False
        _d=getattr(criteria,'selection_date',None)
        if not isinstance(_d,(datetime,date)): return False
        _dd=_d.date() if isinstance(_d,datetime) else _d
        from datetime import timedelta as _td
        if _dd>date.today()+_td(days=1): return False
        return True

    @staticmethod
    def _validate_custom_criteria(custom_criteria, allowed) -> bool:
        """未知键/非有限/bool阈值/min>max 一律 False,拼写错误不假装已筛选。"""
        if not isinstance(custom_criteria, dict): return False
        if set(custom_criteria) - set(allowed): return False
        for _k,_v in custom_criteria.items():
            if isinstance(_v,bool) or not isinstance(_v,(int,float)) or not _math.isfinite(_v):
                return False
        for _k in list(custom_criteria):
            if _k.startswith('min_'):
                _mx='max_'+_k[4:]
                if _mx in custom_criteria and custom_criteria[_k] > custom_criteria[_mx]:
                    return False
        return True

    @staticmethod
    def _cache_key(asset_type, symbol: str):
        _at = getattr(asset_type, 'value', asset_type)
        return (str(_at), symbol.strip() if isinstance(symbol, str) else symbol)

    def cache_fundamental_data(self, fundamental_data: FundamentalData):
        """缓存基本面数据;键含资产类型,同 symbol 不同资产不串号;空 symbol 拒绝"""
        _sym = getattr(fundamental_data, 'symbol', None)
        if not isinstance(_sym, str) or not _sym.strip():
            raise ValueError(f"基本面数据 symbol 为空,拒绝缓存: {_sym!r}")
        _key = self._cache_key(getattr(fundamental_data, 'asset_type', self.asset_type), _sym)
        if len(self._fundamental_data_cache) >= 1000 and _key not in self._fundamental_data_cache:
            self._fundamental_data_cache.pop(next(iter(self._fundamental_data_cache)))
        self._fundamental_data_cache[_key] = (_copy.deepcopy(fundamental_data), _time.time())
        logger.debug(f"缓存基本面数据: {_key}")

    def get_cached_fundamental_data(self, symbol: str, asset_type=None) -> Optional[FundamentalData]:
        """获取缓存的基本面数据

        Args:
            symbol: 标的代码

        Returns:
            Optional[FundamentalData]: 基本面数据，如果不存在则返回None
        """
        if not isinstance(symbol, str) or not symbol.strip():
            return None
        _key = self._cache_key(asset_type if asset_type is not None else self.asset_type, symbol)
        _entry = self._fundamental_data_cache.get(_key)
        if not _entry:
            return None
        _data, _ts = _entry if isinstance(_entry, tuple) else (_entry, 0)
        if not is_fresh_ts(_ts, self._fundamental_cache_ttl):
            del self._fundamental_data_cache[_key]
            return None  # 陈旧/未来时间戳基本面不冒充新鲜
        return _copy.deepcopy(_data)

    def clear_cache(self):
        """清空缓存"""
        self._fundamental_data_cache.clear()
        logger.debug("清空基本面数据缓存")

    def calculate_scores(
        self,
        fundamental_data_list: List[FundamentalData]
    ) -> Dict[str, float]:
        """批量计算评分

        Args:
            fundamental_data_list: 基本面数据列表

        Returns:
            Dict[str, float]: 评分字典
        """
        scores = {}
        self.last_failed_scores = []
        for fundamental_data in fundamental_data_list:
            try:
                _sym0 = getattr(fundamental_data, 'symbol', None)
                if not isinstance(_sym0, str) or not _sym0.strip():
                    self.last_failed_scores.append(repr(_sym0))
                    logger.warning(f"空 symbol 评分拒绝: {_sym0!r}")
                    continue
                if fundamental_data.symbol in scores:
                    self.last_failed_scores.append(fundamental_data.symbol)
                    logger.warning(f"重复symbol评分跳过: {fundamental_data.symbol}")
                    continue
                score = self.calculate_score(fundamental_data)
                if (score is None or isinstance(score, bool) or not isinstance(score, (int, float))
                        or not _math.isfinite(score) or not (0 <= score <= 100)):
                    self.last_failed_scores.append(fundamental_data.symbol)
                    continue
                scores[fundamental_data.symbol] = score
                logger.debug(f"计算评分: {fundamental_data.symbol} = {score:.2f}")
            except Exception as e:
                _sym=getattr(fundamental_data,'symbol',None) or repr(fundamental_data)[:80]
                logger.error(f"计算评分失败: {_sym}, 错误: {e}")
                self.last_failed_scores.append(_sym)

        return scores

    def filter_by_score(
        self,
        scores: Dict[str, float],
        min_score: float
    ) -> Dict[str, float]:
        """根据评分过滤

        Args:
            scores: 评分字典
            min_score: 最小评分

        Returns:
            Dict[str, float]: 过滤后的评分字典
        """
        if isinstance(min_score, bool) or not isinstance(min_score, (int, float)) or not _math.isfinite(min_score):
            return {}
        return {
            symbol: score
            for symbol, score in scores.items()
            if isinstance(symbol, str) and symbol.strip()
            and isinstance(score, (int, float)) and not isinstance(score, bool)
            and _math.isfinite(score) and 0 <= score <= 100 and score >= min_score
        }

    def select_top_assets(
        self,
        scores: Dict[str, float],
        max_assets: int
    ) -> List[str]:
        """选择评分最高的资产

        Args:
            scores: 评分字典
            max_assets: 最大资产数量

        Returns:
            List[str]: 选中的资产列表
        """
        if isinstance(max_assets, bool) or not isinstance(max_assets, int) or max_assets <= 0:
            return []
        sorted_assets = sorted(
            ((k, v) for k, v in scores.items()
             if isinstance(k, str) and k.strip()
             and isinstance(v, (int, float)) and not isinstance(v, bool) and _math.isfinite(v) and 0 <= v <= 100),
            key=lambda x: x[1],
            reverse=True
        )

        selected_assets = [
            symbol for symbol, score in sorted_assets[:max_assets]
        ]

        logger.info(f"选择前{max_assets}个资产: {selected_assets}")
        return selected_assets

    def get_strategy_info(self) -> Dict[str, Any]:
        """获取策略信息

        Returns:
            Dict[str, Any]: 策略信息
        """
        return {
            "asset_type": self.asset_type.value,
            "strategy_type": self.strategy_type.value,
            "strategy_name": self.__class__.__name__,
            "description": self.get_description()
        }

    @abstractmethod
    def get_description(self) -> str:
        """获取策略描述

        Returns:
            str: 策略描述
        """
        pass

    def __repr__(self) -> str:
        return (f"{self.__class__.__name__}("
                f"asset_type={self.asset_type.value}, "
                f"strategy_type={self.strategy_type.value})")
