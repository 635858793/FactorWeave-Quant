"""
基本面数据抽象基类

定义所有基本面数据类必须实现的接口，提供统一的基本面数据处理能力
作者：FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-19
"""

import copy
import math
from abc import ABC, abstractmethod
from datetime import date
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field
from enum import Enum

import numpy as np
from loguru import logger

from core.plugin_types import AssetType


class FundamentalScoreLevel(Enum):
    """基本面评分等级"""
    EXCELLENT = "excellent"
    GOOD = "good"
    MODERATE = "moderate"
    POOR = "poor"
    VERY_POOR = "very_poor"
    UNKNOWN = "unknown"  # 无有效指标未评估,不判极差


class FundamentalScoreCategory(Enum):
    """基本面评分类别"""
    VALUATION = "valuation"  # 估值
    PROFITABILITY = "profitability"  # 盈利能力
    GROWTH = "growth"  # 成长性
    FINANCIAL_HEALTH = "financial_health"  # 财务健康


@dataclass
class FundamentalIndicator:
    """基本面指标"""
    name: str  # 指标名称
    value: float  # 指标值
    weight: float = 1.0  # 权重
    min_value: float = 0.0  # 最小值
    max_value: float = 100.0  # 最大值
    description: str = ""  # 描述
    is_reverse: bool = False  # 是否反向指标（值越小越好）
    normalization_type: str = "linear"  # 归一化类型：linear, logarithmic
    normalized_override: Optional[float] = None  # 语义最差值(如负PE)显式0分,不靠钳位冒充最优

    def __post_init__(self):
        from core.bool_parsing import strict_bool
        self.is_reverse = strict_bool(self.is_reverse)

    def get_normalized_value(self) -> Optional[float]:
        """获取归一化后的值（0-1）;值/区间无效返回None未评估(NaN不得钳成满分1.0)"""
        try:
            if self.normalized_override is not None:
                if not np.isfinite(self.normalized_override):
                    return None  # NaN override不得钳制成满分
                return max(0.0, min(1.0, float(self.normalized_override)))
            if (self.value is None or isinstance(self.value, bool)
                    or not np.isfinite(self.value)
                    or not np.isfinite(self.min_value) or not np.isfinite(self.max_value)
                    or self.max_value <= self.min_value):
                return None

            normalized = (self.value - self.min_value) / (self.max_value - self.min_value)
            normalized = max(0.0, min(1.0, normalized))

            if self.is_reverse:
                normalized = 1.0 - normalized

            if self.normalization_type == "logarithmic":
                if normalized > 0:
                    normalized = np.log(normalized + 1) / np.log(2)

            return normalized
        except Exception as e:
            logger.error(f"归一化指标失败: {self.name}, 错误: {e}")
            return None


class FundamentalDataBase(ABC):
    """基本面数据抽象基类"""

    EXPECTED_INDICATOR_COUNT: Optional[int] = None
    MIN_COVERAGE = 0.3       # 低于此覆盖率未评估(None/UNKNOWN)
    FULL_COVERAGE = 0.6      # 低于此覆盖率等级降级封顶 MODERATE

    def __init__(self, asset_type: str, asset_code: str, raw_data: Dict[str, Any]):
        """
        初始化基本面数据

        Args:
            asset_type: 资产类型
            asset_code: 资产代码
            raw_data: 原始数据
        """
        if not isinstance(asset_code, str) or not asset_code.strip():
            raise ValueError("asset_code 必须为非空字符串")
        if not isinstance(raw_data, dict):
            raise ValueError("raw_data 必须为 dict")
        asset_code = asset_code.strip()
        for _k in ('symbol', 'code', 'asset_code', 'stock_code'):
            _v = raw_data.get(_k)
            if _v is not None and str(_v).strip() and str(_v).strip() != asset_code:
                raise ValueError(f"raw_data 身份字段 {_k}={_v!r} 与 asset_code={asset_code!r} 不一致")
        self.asset_type = asset_type
        self.asset_code = asset_code
        self.raw_data = copy.deepcopy(raw_data)
        self._indicators: Dict[str, FundamentalIndicator] = {}
        self._score: Optional[float] = None
        self._invalid_fields: Dict[str, str] = {}

    @property
    def symbol(self) -> str:
        return self.asset_code

    @abstractmethod
    def _calculate_indicators(self):
        """计算基本面指标（子类实现）"""
        pass

    def _coerce_raw_number(self, key: str) -> float:
        """逐字段隔离取数:缺失/None->nan;bool/非数值/非有限->nan 并记 invalid 披露。
        不抛错,单字段坏不拖垮整类其余字段。"""
        if key not in self.raw_data or self.raw_data.get(key) is None:
            return float('nan')
        v = self.raw_data[key]
        if isinstance(v, bool):
            self._invalid_fields[key] = 'bool_not_number'
            return float('nan')
        try:
            fv = float(v)
        except (TypeError, ValueError):
            self._invalid_fields[key] = 'not_numeric'
            return float('nan')
        if not math.isfinite(fv):
            self._invalid_fields[key] = 'non_finite'
            return float('nan')
        self._invalid_fields.pop(key, None)
        return fv

    @property
    def invalid_fields(self) -> Dict[str, str]:
        return dict(getattr(self, '_invalid_fields', {}))

    def _valid_indicator_count(self) -> int:
        return sum(1 for i in self._indicators.values()
                   if i.get_normalized_value() is not None
                   and not isinstance(i.weight, bool)
                   and isinstance(i.weight, (int, float)) and i.weight > 0)

    @property
    def coverage(self) -> Optional[float]:
        expected = self.EXPECTED_INDICATOR_COUNT
        valid = self._valid_indicator_count()
        if expected:
            return min(1.0, valid / expected)
        denom = valid + len(getattr(self, '_invalid_fields', {}))
        return (valid / denom) if denom else None

    def add_indicator(self, indicator: FundamentalIndicator):
        """添加指标(深拷贝入仓,外部活引用改值不污染缓存分)"""
        self._indicators[indicator.name] = copy.deepcopy(indicator)
        self._score = None  # 指标变更失效旧分
        if hasattr(self, '_score_level'):
            self._score_level = None

    def get_indicator(self, name: str) -> Optional[FundamentalIndicator]:
        """获取指标(深拷贝,改返回值不影响内部与缓存分)"""
        ind = self._indicators.get(name)
        return copy.deepcopy(ind) if ind is not None else None

    def get_all_indicators(self) -> Dict[str, FundamentalIndicator]:
        """获取所有指标(深拷贝)"""
        return copy.deepcopy(self._indicators)

    def get_score(self) -> Optional[float]:
        """获取基本面评分（0-100）;覆盖率<MIN_COVERAGE 未评估返 None;
        invalid 字段按 0 分计入拉低并披露,不剔除抬分。"""
        if self._score is not None:
            return self._score
        if not self._indicators:
            return None
        cov = self.coverage
        if cov is not None and cov < self.MIN_COVERAGE:
            return None  # 覆盖不足未评估,单指标不得满分 EXCELLENT
        total_weight = 0.0
        weighted_score = 0.0
        valid = 0
        for indicator in self._indicators.values():
            normalized_value = indicator.get_normalized_value()
            if (normalized_value is None or isinstance(indicator.weight, bool)
                    or not isinstance(indicator.weight, (int, float))
                    or not indicator.weight > 0):
                continue
            weighted_score += normalized_value * indicator.weight
            total_weight += indicator.weight
            valid += 1
        if total_weight <= 0:
            return None
        score = weighted_score / total_weight * 100
        invalid_n = len(getattr(self, '_invalid_fields', {}))
        if invalid_n:
            score *= valid / (valid + invalid_n)  # 非有限/坏字段拉低,不剔除抬分
        self._score = score
        return self._score

    def get_score_level(self) -> FundamentalScoreLevel:
        """获取基本面评分等级"""
        score = self.get_score()
        if score is None:
            return FundamentalScoreLevel.UNKNOWN
        cov = self.coverage
        if cov is not None and cov < self.FULL_COVERAGE and score >= 40:
            return FundamentalScoreLevel.MODERATE  # 覆盖不足降级封顶
        if score >= 80:
            return FundamentalScoreLevel.EXCELLENT
        elif score >= 60:
            return FundamentalScoreLevel.GOOD
        elif score >= 40:
            return FundamentalScoreLevel.MODERATE
        elif score >= 20:
            return FundamentalScoreLevel.POOR
        else:
            return FundamentalScoreLevel.VERY_POOR

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'asset_type': self.asset_type,
            'asset_code': self.asset_code,
            'score': self.get_score(),
            'score_level': self.get_score_level().value,
            'coverage': self.coverage,
            'invalid_fields': self.invalid_fields,
            'degraded': bool(self.invalid_fields) or (self.coverage is not None and self.coverage < self.FULL_COVERAGE),
            'indicators': {
                name: {
                    'value': indicator.value,
                    'normalized_value': indicator.get_normalized_value(),
                    'weight': indicator.weight,
                    'description': indicator.description
                }
                for name, indicator in self._indicators.items()
            }
        }

    def __str__(self) -> str:
        """字符串表示"""
        return f"FundamentalData(type={self.asset_type}, code={self.asset_code}, score={self.get_score()})"

    def __repr__(self) -> str:
        """对象表示"""
        return self.__str__()
