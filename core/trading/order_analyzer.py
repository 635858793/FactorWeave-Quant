"""
订单分析器

负责订单数据分析
"""

from loguru import logger
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional, Tuple
from dataclasses import dataclass
from enum import Enum
import statistics

from core.trading.order_models import Order, OrderFill, OrderQuery, OrderType, OrderStatus
from core.trading.order_repository import OrderRepository, get_order_repository
from core.containers import ServiceContainer
from core.events import EventBus
from core.plugin_types import AssetType
from collections import defaultdict
import json



def _pct(v, digits=2):
    """None=未评估显--,不格式化崩溃也不假0%"""
    return "--" if v is None else f"{v:.{digits}%}"

def _report_exportable(report):
    """空/错误/未评估报告不得导出报成功。返回错误串或 None。
    统一标记口径:assessed='false'/degraded=1/error=dict 均拒绝。"""
    if not isinstance(report, dict) or not report:
        return 'empty_report'
    from core.bool_parsing import markers_bad as _mb_oa, \
        strict_bool as _sb_oa, is_valid_bool_value as _ivb_oa
    if _mb_oa(report.get, lambda _k: _k in report):
        return f"report_not_assessed:{report.get('error') or 'markers_bad'}"
    for _k in ('success', 'ok'):
        if _k in report and (not _ivb_oa(report.get(_k))
                             or not _sb_oa(report.get(_k))):
            return 'report_not_assessed:success_false'
    return None


def _chart_section(report, section, keys, lo=None, hi=None, integer=False):
    """图表组件齐全/有限/在域校验:缺失填0、NaN 照常出图一律拒绝。
    返回 float 列表或 None。"""
    import math as _m
    if not isinstance(report, dict):
        return None
    if _report_exportable(report) is not None:
        return None
    _sec = report.get(section)
    if not isinstance(_sec, dict) or not _sec:
        return None
    from core.bool_parsing import markers_bad as _mb_cs
    if _mb_cs(_sec.get, lambda _k: _k in _sec):
        return None
    _vals = []
    for _k in keys:
        if _k not in _sec:
            return None
        _v = _sec[_k]
        if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                or not _m.isfinite(_v):
            return None
        if integer and int(_v) != _v:
            return None
        if lo is not None and _v < lo:
            return None
        if hi is not None and _v > hi:
            return None
        _vals.append(float(_v))
    return _vals


def _atomic_write_text(file_path, text):
    """同目录 tmp 写完再 os.replace:序列化/写入失败不截断旧文件假成功。"""
    import os, tempfile
    _dir = os.path.dirname(os.path.abspath(str(file_path)))
    os.makedirs(_dir, exist_ok=True)
    fd, _tmp = tempfile.mkstemp(dir=_dir, prefix='.tmp_export_', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        os.replace(_tmp, file_path)
    except Exception:
        try:
            os.unlink(_tmp)
        except OSError:
            pass
        raise

def _oa_count(obj, name):
    """计数校验(iter221):须非负整数(bool/负数/小数拒绝)。"""
    _v = getattr(obj, name)
    if isinstance(_v, bool) or not isinstance(_v, int) or _v < 0:
        raise ValueError(f'{name}须非负整数: {_v!r}')


def _oa_num(obj, name, lo=None, hi=None, allow_none=True):
    """数值校验:有限;None=未评估合法保留(allow_none时)。"""
    import math as _m
    _v = getattr(obj, name)
    if _v is None and allow_none:
        return
    if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
            or not _m.isfinite(_v) \
            or (lo is not None and _v < lo) \
            or (hi is not None and _v > hi):
        raise ValueError(f'{name}非法: {_v!r}')


def _oa_common(obj):
    """四分析类共用:period非空、eligible/bad计数、coverage[0,1]、
    bad不得超过eligible。"""
    if not isinstance(obj.period, str) or not obj.period.strip():
        raise ValueError(f'period须非空字符串: {obj.period!r}')
    obj.period = obj.period.strip()
    _oa_count(obj, 'eligible_count')
    _oa_count(obj, 'bad_count')
    if obj.bad_count > obj.eligible_count:
        raise ValueError('bad_count超过eligible_count')
    _oa_num(obj, 'coverage', 0.0, 1.0, allow_none=False)


def _oa_strict_bool(obj, name):
    if not isinstance(getattr(obj, name), bool):
        raise ValueError(f'{name}须严格bool: {getattr(obj, name)!r}')


def _oa_finite(v, lo=None, hi=None):
    """有限数值或None(未评估):NaN/Inf/bool/字符串不得进统计。"""
    import math as _m
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not _m.isfinite(float(v)):
        return None
    _f = float(v)
    if (lo is not None and _f < lo) or (hi is not None and _f > hi):
        return None
    return _f


def _oa_is_assessed(obj):
    """assessed须严格True(iter222):'false'/1/None均未评估。"""
    return getattr(obj, 'assessed', None) is True


def _oa_analysis_degraded(a):
    """分析对象降级判定:degraded非严格False(True或坏标记)、
    assessed在场非严格True、total_orders为0/坏值均降级。"""
    if hasattr(a, 'degraded') and getattr(a, 'degraded') is not False:
        return True
    if hasattr(a, 'assessed') and getattr(a, 'assessed') is not True:
        return True
    if hasattr(a, 'total_orders'):
        _t = getattr(a, 'total_orders')
        if isinstance(_t, bool) or not isinstance(_t, int) or _t == 0:
            return True
    return False


class AnalysisPeriod(Enum):
    """分析周期"""
    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"
    CUSTOM = "custom"


@dataclass
class OrderExecutionAnalysis:
    """订单执行分析"""
    period: str
    total_orders: int
    filled_orders: int
    cancelled_orders: int
    rejected_orders: int
    fill_rate: float
    avg_execution_time: float
    avg_fill_ratio: float
    total_value: float
    filled_value: float
    total_commission: float
    avg_order_value: float
    avg_fill_value: float
    eligible_count: int = 0
    bad_count: int = 0
    coverage: float = 0.0  # 默认fail-closed:未评估不得满覆盖

    def __post_init__(self):
        # iter221构造校验:计数非负、比率[0,1]、金额非负有限;
        # None=未评估合法保留,999/-5直构拒绝
        _oa_common(self)
        for _f in ('total_orders', 'filled_orders', 'cancelled_orders',
                   'rejected_orders'):
            _oa_count(self, _f)
        if self.filled_orders + self.cancelled_orders \
                + self.rejected_orders > self.total_orders:
            raise ValueError('filled+cancelled+rejected超过total_orders')
        _oa_num(self, 'fill_rate', 0.0, 1.0)
        if self.total_orders > 0 and self.fill_rate is not None and abs(
                self.fill_rate - self.filled_orders / self.total_orders) > 1e-6:
            raise ValueError('fill_rate与filled/total不一致')
        _oa_num(self, 'avg_execution_time', 0.0)
        _oa_num(self, 'avg_fill_ratio', 0.0, 1.0)
        for _f in ('total_value', 'filled_value', 'total_commission'):
            _oa_num(self, _f, 0.0, allow_none=False)
        _oa_num(self, 'avg_order_value', 0.0)
        _oa_num(self, 'avg_fill_value', 0.0)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'period': self.period,
            'total_orders': self.total_orders,
            'filled_orders': self.filled_orders,
            'cancelled_orders': self.cancelled_orders,
            'rejected_orders': self.rejected_orders,
            'fill_rate': self.fill_rate,
            'avg_execution_time': self.avg_execution_time,
            'avg_fill_ratio': self.avg_fill_ratio,
            'total_value': self.total_value,
            'filled_value': self.filled_value,
            'total_commission': self.total_commission,
            'avg_order_value': self.avg_order_value,
            'avg_fill_value': self.avg_fill_value,
            'eligible_count': self.eligible_count,
            'bad_count': self.bad_count,
            'coverage': self.coverage
        }


@dataclass
class SlippageAnalysis:
    """滑点分析"""
    period: str
    avg_slippage: float
    max_slippage: float
    min_slippage: float
    slippage_std: float
    positive_slippage_count: int
    negative_slippage_count: int
    avg_positive_slippage: float
    avg_negative_slippage: float
    avg_abs_slippage: float = 0.0
    sample_count: int = 0
    assessed: bool = False
    eligible_count: int = 0
    bad_count: int = 0
    coverage: float = 0.0  # 默认fail-closed:未评估不得满覆盖
    weighting_basis: str = 'filled_notional'

    def __post_init__(self):
        _oa_common(self)
        _oa_strict_bool(self, 'assessed')
        for _f in ('positive_slippage_count', 'negative_slippage_count',
                   'sample_count'):
            _oa_count(self, _f)
        if self.positive_slippage_count + self.negative_slippage_count \
                > self.sample_count and self.sample_count:
            raise ValueError('正负滑点计数超过sample_count')
        for _f in ('avg_slippage', 'max_slippage', 'min_slippage'):
            _oa_num(self, _f)
        _oa_num(self, 'slippage_std', 0.0)
        _oa_num(self, 'avg_positive_slippage', 0.0)
        _oa_num(self, 'avg_negative_slippage', None, 0.0)
        _oa_num(self, 'avg_abs_slippage', 0.0, allow_none=False)
        if self.min_slippage is not None and self.max_slippage is not None \
                and self.min_slippage > self.max_slippage:
            raise ValueError('min_slippage超过max_slippage')
        if self.assessed and self.sample_count == 0:
            raise ValueError('assessed=True但sample_count=0未评估冒充')
        if self.assessed and (self.avg_slippage is None
                              or self.max_slippage is None
                              or self.min_slippage is None):
            raise ValueError('assessed=True但滑点指标未评估')
        if not isinstance(self.weighting_basis, str) \
                or not self.weighting_basis.strip():
            raise ValueError('weighting_basis须非空字符串')

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'period': self.period,
            'avg_slippage': self.avg_slippage,
            'max_slippage': self.max_slippage,
            'min_slippage': self.min_slippage,
            'slippage_std': self.slippage_std,
            'positive_slippage_count': self.positive_slippage_count,
            'negative_slippage_count': self.negative_slippage_count,
            'avg_positive_slippage': self.avg_positive_slippage,
            'avg_negative_slippage': self.avg_negative_slippage,
            'avg_abs_slippage': self.avg_abs_slippage,
            'sample_count': self.sample_count,
            'assessed': self.assessed,
            'eligible_count': self.eligible_count,
            'bad_count': self.bad_count,
            'coverage': self.coverage,
            'weighting_basis': self.weighting_basis
        }


@dataclass
class VolumeAnalysis:
    """成交量分析"""
    period: str
    total_volume: int
    avg_volume_per_order: int
    max_volume: int
    min_volume: int
    volume_std: float
    buy_volume: int
    sell_volume: int
    buy_sell_ratio: Optional[float]
    eligible_count: int = 0
    bad_count: int = 0
    coverage: float = 0.0  # 默认fail-closed:未评估不得满覆盖

    def __post_init__(self):
        _oa_common(self)
        _oa_num(self, 'total_volume', 0.0, allow_none=False)
        for _f in ('avg_volume_per_order', 'max_volume', 'min_volume',
                   'volume_std'):
            _oa_num(self, _f, 0.0)
        _oa_num(self, 'buy_volume', 0.0, allow_none=False)
        _oa_num(self, 'sell_volume', 0.0, allow_none=False)
        _oa_num(self, 'buy_sell_ratio', 0.0)
        if self.min_volume is not None and self.max_volume is not None \
                and self.min_volume > self.max_volume:
            raise ValueError('min_volume超过max_volume')

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'period': self.period,
            'total_volume': self.total_volume,
            'avg_volume_per_order': self.avg_volume_per_order,
            'max_volume': self.max_volume,
            'min_volume': self.min_volume,
            'volume_std': self.volume_std,
            'buy_volume': self.buy_volume,
            'sell_volume': self.sell_volume,
            'buy_sell_ratio': self.buy_sell_ratio,
            'eligible_count': self.eligible_count,
            'bad_count': self.bad_count,
            'coverage': self.coverage
        }


@dataclass
class OrderEfficiencyAnalysis:
    """订单效率分析"""
    period: str
    efficiency_score: float
    fill_efficiency: float
    cost_efficiency: float
    time_efficiency: float
    overall_rating: str
    assessed: bool = False  # 默认未评估,成功路径显式True
    missing_components: tuple = ()
    coverage: float = 0.0  # 默认fail-closed:未评估不得满覆盖
    eligible_count: int = 0
    bad_count: int = 0
    degraded: bool = False

    def __post_init__(self):
        _oa_common(self)
        _oa_strict_bool(self, 'assessed')
        _oa_strict_bool(self, 'degraded')
        for _f in ('efficiency_score', 'fill_efficiency',
                   'cost_efficiency', 'time_efficiency'):
            _oa_num(self, _f, 0.0, 1.0)
        if self.assessed and (self.efficiency_score is None
                              or self.fill_efficiency is None
                              or self.cost_efficiency is None
                              or self.time_efficiency is None):
            raise ValueError('assessed=True但效率分项未评估')
        if not isinstance(self.overall_rating, str) \
                or not self.overall_rating.strip():
            raise ValueError('overall_rating须非空字符串')
        if isinstance(self.missing_components, (str, bytes)) or not isinstance(
                self.missing_components, (list, tuple)) or any(
                not isinstance(_x, str) for _x in self.missing_components):
            raise ValueError('missing_components须字符串列表')
        self.missing_components = tuple(self.missing_components)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'period': self.period,
            'efficiency_score': self.efficiency_score,
            'assessed': self.assessed,
            'missing_components': list(self.missing_components),
            'coverage': self.coverage,
            'eligible_count': self.eligible_count,
            'bad_count': self.bad_count,
            'degraded': self.degraded,
            'fill_efficiency': self.fill_efficiency,
            'cost_efficiency': self.cost_efficiency,
            'time_efficiency': self.time_efficiency,
            'overall_rating': self.overall_rating
        }


class OrderAnalyzer:
    """订单分析器"""

    def __init__(self, service_container: ServiceContainer, event_bus: EventBus):
        self.service_container = service_container
        self.event_bus = event_bus

        self.repository: OrderRepository = None

        self._initialize()

        logger.info("订单分析器初始化完成")

    def _initialize(self):
        """初始化"""
        # R255-P2: 共用模块级单例, 保证 OrderCache 一致性
        self.repository = get_order_repository(self.service_container, self.event_bus)

    def _query_orders_paged(self, start_time=None, end_time=None, stock_code=None, max_orders=200000):
        """分页拉订单:时间下推SQL;超上限显式报错不静默截断冒充全量,
        也不无界全量进内存。"""
        try:
            return self.repository.iter_orders(OrderQuery(
                stock_code=stock_code, start_time=start_time, end_time=end_time, sort_order='asc'),
                max_total=max_orders)
        except RuntimeError as e:
            raise ValueError(f"订单分析样本超上限{max_orders},请缩小时间范围") from e

    @staticmethod
    def _order_identity(order):
        """订单身份键 (account_id, asset_type, order_id);缺失返None。

        跨账户/跨资产同 order_id 是不同订单不得误剔;身份任一
        缺失返None标坏(iter209),各分析入口计入 bad/coverage。
        """
        _acct = getattr(order, 'account_id', None)
        _at = getattr(order, 'asset_type', None)
        _at = getattr(_at, 'value', _at)
        _oid = getattr(order, 'order_id', None)
        if not isinstance(_acct, str) or not _acct.strip():
            return None
        if not isinstance(_at, str) or not _at.strip():
            return None
        if not isinstance(_oid, str) or not _oid.strip():
            return None
        return (_acct.strip(), _at.strip().lower(), _oid.strip())

    @staticmethod
    def _dedup_orders(orders):
        """按身份键去重(保留首条):双计会虚增成交量/金额。

        返回 (unique, duplicate_count)。身份完整按
        (account_id, asset_type, order_id) 去重;身份缺失单保留
        在样本内由各入口标坏(与其它坏单口径一致,不静默丢弃),
        仅 order_id 相同且缺失维度相同时按同单去重防双计;
        order_id 本身缺失无法判重,逐条保留标坏。
        """
        _seen = set()
        _unique = []
        _dup = 0
        for _o in orders:
            _key = OrderAnalyzer._order_identity(_o)
            if _key is None:
                _oid = getattr(_o, 'order_id', None)
                if isinstance(_oid, str) and _oid.strip():
                    _acct = getattr(_o, 'account_id', None)
                    _at = getattr(_o, 'asset_type', None)
                    _at = getattr(_at, 'value', _at)
                    _key = (
                        _acct.strip() if isinstance(_acct, str)
                        and _acct.strip() else None,
                        _at.strip().lower() if isinstance(_at, str)
                        and _at.strip() else None,
                        _oid.strip())
                else:
                    _unique.append(_o)
                    continue
            if _key in _seen:
                _dup += 1
                continue
            _seen.add(_key)
            _unique.append(_o)
        return _unique, _dup

    def analyze_order_execution(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                             start_time: Optional[datetime] = None,
                             end_time: Optional[datetime] = None, _orders=None) -> OrderExecutionAnalysis:
        """分析订单执行"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始分析订单执行: {period.value}")

            # 1. 确定时间范围
            start_time, end_time = self._get_period_range(period, start_time, end_time)

            # 2. 查询订单
            orders = _orders if _orders is not None else self._query_orders_paged(start_time, end_time)

            # 3. 过滤时间范围内的订单
            period_orders = [o for o in orders if start_time <= o.create_time <= end_time]
            _eligible_total = len(period_orders)
            period_orders, _dup_n = self._dedup_orders(period_orders)

            if not period_orders:
                logger.warning("时间范围内没有订单")
                _empty = self._empty_execution_analysis(period.value)
                if _eligible_total:
                    # 全坏/全重复:保留 eligible/bad/coverage 不清零
                    _empty.eligible_count = _eligible_total
                    _empty.bad_count = _eligible_total
                    _empty.coverage = 0.0
                return _empty

            # 4. 统计订单状态
            total_orders = len(period_orders)
            filled_orders = len([o for o in period_orders if o.order_status == OrderStatus.FILLED])
            cancelled_orders = len([o for o in period_orders if o.order_status == OrderStatus.CANCELLED])
            rejected_orders = len([o for o in period_orders if o.order_status == OrderStatus.REJECTED])

            # 5. 计算成交率
            fill_rate = filled_orders / total_orders if total_orders > 0 else 0

            # 6. 计算平均执行时间
            execution_times = [
                (order.execute_time - order.create_time).total_seconds()
                for order in period_orders
                if order.execute_time and order.create_time
                and order.execute_time >= order.create_time
            ]

            avg_execution_time = statistics.mean(execution_times) if execution_times else None

            # 7. 计算平均成交比例
            import math as _m
            def _ratio(o):
                if (isinstance(o.filled_quantity,(int,float)) and not isinstance(o.filled_quantity,bool)
                        and isinstance(o.order_quantity,(int,float)) and not isinstance(o.order_quantity,bool)
                        and _m.isfinite(o.filled_quantity) and _m.isfinite(o.order_quantity) and o.order_quantity>0):
                    return o.filled_quantity/o.order_quantity  # 数量复算,不信存量fill_ratio
                return o.fill_ratio if isinstance(o.fill_ratio,(int,float)) and not isinstance(o.fill_ratio,bool) and _m.isfinite(o.fill_ratio) and 0<=o.fill_ratio<=1 else None
            fill_ratios = [r for r in (_ratio(o) for o in period_orders) if r is not None and 0<=r<=1]
            avg_fill_ratio = statistics.mean(fill_ratios) if fill_ratios else None

            # 8. 计算订单价值
            def _fin(v): return float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) and v>=0 else 0.0
            total_value = sum(_fin(o.total_value) for o in period_orders)
            filled_value = sum(_fin(o.filled_value) for o in period_orders)
            total_commission = sum(_fin(o.commission) for o in period_orders)

            def _bad(o):
                import math as _mm
                if self._order_identity(o) is None: return True
                for _v in (o.commission, o.filled_value, o.total_value):
                    if not (isinstance(_v,(int,float)) and not isinstance(_v,bool) and _mm.isfinite(_v) and _v>=0): return True
                # fill_ratio 本体须有限且在 [0,1]:NaN 与复算值比较恒 False
                # 会漏检,须先验本体再勾稽
                _fr = getattr(o, 'fill_ratio', None)
                if _fr is not None and (isinstance(_fr, bool)
                        or not isinstance(_fr, (int, float))
                        or not _mm.isfinite(_fr) or not (0 <= _fr <= 1)):
                    return True
                _r=_ratio(o)
                if _r is not None and isinstance(o.fill_ratio,(int,float)) and abs(_r-o.fill_ratio)>1e-6: return True
                # 金额勾稽:total/filled_value 须与价*量*乘数一致
                _mult = getattr(o, 'contract_multiplier', 1)
                if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) \
                        or not _mm.isfinite(_mult) or _mult <= 0:
                    return True
                for _amt, _px, _qty in (
                        (o.total_value, getattr(o, 'order_price', None),
                         getattr(o, 'order_quantity', None)),
                        (o.filled_value, getattr(o, 'filled_price', None),
                         getattr(o, 'filled_quantity', None))):
                    if all(isinstance(_v, (int, float))
                           and not isinstance(_v, bool) and _mm.isfinite(_v)
                           for _v in (_px, _qty)):
                        _expected = float(_px) * float(_qty) * float(_mult)
                        if abs(float(_amt) - _expected) > max(
                                0.01, abs(_expected) * 1e-6):
                            return True
                if isinstance(o.filled_value, (int, float)) \
                        and isinstance(o.commission, (int, float)) \
                        and o.filled_value > 0 \
                        and o.commission > o.filled_value:
                    return True
                if isinstance(o.filled_quantity,(int,float)) and isinstance(o.order_quantity,(int,float)) and o.filled_quantity>o.order_quantity: return True
                if o.execute_time and o.create_time and o.execute_time<o.create_time: return True
                if o.order_status==OrderStatus.FILLED and not (isinstance(o.filled_price,(int,float)) and not isinstance(o.filled_price,bool) and _mm.isfinite(o.filled_price) and o.filled_price>0): return True
                return False
            _bad_n=sum(1 for o in period_orders if _bad(o)) + _dup_n
            avg_order_value = total_value / total_orders if total_orders > 0 else 0
            _n=len([o for o in period_orders if isinstance(o.filled_quantity,(int,float)) and not isinstance(o.filled_quantity,bool) and o.filled_quantity>0]); avg_fill_value = filled_value/_n if _n else None

            # 9. 生成分析结果
            analysis = OrderExecutionAnalysis(
                period=period.value,
                total_orders=total_orders,
                filled_orders=filled_orders,
                cancelled_orders=cancelled_orders,
                rejected_orders=rejected_orders,
                fill_rate=fill_rate,
                avg_execution_time=avg_execution_time,
                avg_fill_ratio=avg_fill_ratio,
                total_value=total_value,
                filled_value=filled_value,
                total_commission=total_commission,
                avg_order_value=avg_order_value,
                avg_fill_value=avg_fill_value,
                eligible_count=_eligible_total, bad_count=_bad_n,
                coverage=(_eligible_total-_bad_n)/_eligible_total if _eligible_total else 0.0
            )

            logger.info(f"订单执行分析完成: {analysis.to_dict()}")
            return analysis

        except Exception as e:
            logger.error(f"分析订单执行异常: {e}"); raise

    def analyze_slippage(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                       start_time: Optional[datetime] = None,
                       end_time: Optional[datetime] = None, _orders=None) -> SlippageAnalysis:
        """分析滑点"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始分析滑点: {period.value}")

            # 1. 确定时间范围
            start_time, end_time = self._get_period_range(period, start_time, end_time)

            # 2. 查询已成交订单
            orders = _orders if _orders is not None else self._query_orders_paged(start_time, end_time)

            # 3. 过滤时间范围内的订单
            period_orders = [o for o in orders if start_time <= o.create_time <= end_time]
            _eligible_filled = sum(
                1 for o in period_orders
                if isinstance(getattr(o, 'filled_quantity', None), (int, float))
                and not isinstance(o.filled_quantity, bool)
                and o.filled_quantity > 0)
            period_orders, _dup_n = self._dedup_orders(period_orders)

            if not period_orders:
                logger.warning("时间范围内没有已成交订单")
                _empty = self._empty_slippage_analysis(period.value)
                if _eligible_filled:
                    _empty.eligible_count = _eligible_filled
                    _empty.bad_count = _eligible_filled
                    _empty.coverage = 0.0
                return _empty

            # 4. 计算滑点(正=不利),按成交名义额(量*价*乘数)加权:
            # 小单大滑点不得与大单等权扭曲均值
            def _slip(o):
                # 未知 order_type 方向未知:返回 None 剔除计 bad,
                # 不得默认按卖出方向取反冒充滑点
                raw = (o.filled_price - o.order_price) / o.order_price
                if o.order_type in (OrderType.BUY, OrderType.COVER):
                    return raw
                if o.order_type in (OrderType.SELL, OrderType.SHORT):
                    return -raw
                return None
            import math as _m
            _pairs = []
            for o in period_orders:
                if self._order_identity(o) is None:
                    continue  # 身份缺失标坏,不进滑点样本
                if not (isinstance(o.filled_quantity, (int, float))
                        and not isinstance(o.filled_quantity, bool)
                        and o.filled_quantity > 0
                        and isinstance(o.order_price, (int, float))
                        and not isinstance(o.order_price, bool)
                        and isinstance(o.filled_price, (int, float))
                        and not isinstance(o.filled_price, bool)
                        and _m.isfinite(o.order_price)
                        and _m.isfinite(o.filled_price)
                        and o.order_price > 0 and o.filled_price > 0):
                    continue
                _mult = getattr(o, 'contract_multiplier', 1)
                if isinstance(_mult, bool) or not isinstance(_mult, (int, float)) \
                        or not _m.isfinite(float(_mult)) or float(_mult) <= 0:
                    continue
                _s = _slip(o)
                _w = float(o.filled_quantity) * float(o.order_price) * float(_mult)
                if _s is not None and _m.isfinite(_s) and _m.isfinite(_w) and _w > 0:
                    _pairs.append((_s, _w))
            slippages = [_s for _s, _w in _pairs]
            if not slippages:
                logger.warning("没有可计算的滑点数据")
                _empty = self._empty_slippage_analysis(period.value)
                _empty.eligible_count = _eligible_filled
                _empty.bad_count = _eligible_filled
                _empty.coverage = 0.0
                return _empty
            _wsum = sum(_w for _s, _w in _pairs)
            def _wavg(_sel):
                _sub = [(_s, _w) for _s, _w in _pairs if _sel(_s)]
                _ws = sum(_w for _s, _w in _sub)
                return (sum(_s * _w for _s, _w in _sub) / _ws) if _ws > 0 else None
            avg_slippage = _wavg(lambda _s: True)
            max_slippage = max(slippages)
            min_slippage = min(slippages)
            slippage_std = (_m.sqrt(sum(_w * (_s - avg_slippage) ** 2
                                        for _s, _w in _pairs) / _wsum)
                            if len(slippages) > 1 else None)
            positive_slippage_count = sum(1 for _s in slippages if _s > 0)
            negative_slippage_count = sum(1 for _s in slippages if _s < 0)
            avg_positive_slippage = _wavg(lambda _s: _s > 0)
            avg_negative_slippage = _wavg(lambda _s: _s < 0)
            _eligible = _eligible_filled  # 含重复单:去重剔除计 bad
            analysis = SlippageAnalysis(
                period=period.value,
                avg_slippage=avg_slippage,
                max_slippage=max_slippage,
                min_slippage=min_slippage,
                slippage_std=slippage_std,
                positive_slippage_count=positive_slippage_count,
                negative_slippage_count=negative_slippage_count,
                avg_positive_slippage=avg_positive_slippage,
                avg_negative_slippage=avg_negative_slippage,
                avg_abs_slippage=_wavg(lambda _s: True) if False else
                    sum(abs(_s) * _w for _s, _w in _pairs) / _wsum,
                sample_count=len(slippages), assessed=True,
                eligible_count=_eligible,
                bad_count=max(0, _eligible - len(slippages)),
                coverage=(len(slippages) / _eligible) if _eligible else 0.0,
                weighting_basis='filled_notional'
            )

            logger.info(f"滑点分析完成: {analysis.to_dict()}")
            return analysis

        except Exception as e:
            logger.error(f"分析滑点异常: {e}"); raise

    def analyze_volume(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                    start_time: Optional[datetime] = None,
                    end_time: Optional[datetime] = None, _orders=None) -> VolumeAnalysis:
        """分析成交量"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始分析成交量: {period.value}")

            # 1. 确定时间范围
            start_time, end_time = self._get_period_range(period, start_time, end_time)

            # 2. 查询订单
            orders = _orders if _orders is not None else self._query_orders_paged(start_time, end_time)

            # 3. 过滤时间范围内的订单
            period_orders = [o for o in orders if start_time <= o.create_time <= end_time]
            _elig_total = len(period_orders)
            period_orders, _dup_n = self._dedup_orders(period_orders)

            if not period_orders:
                logger.warning("时间范围内没有订单")
                _empty = self._empty_volume_analysis(period.value)
                if _elig_total:
                    _empty.eligible_count = _elig_total
                    _empty.bad_count = _elig_total
                    _empty.coverage = 0.0
                return _empty

            # 4. 统计成交量
            import math as _m
            _elig=_elig_total
            def _vok(o):
                return (self._order_identity(o) is not None
                       and isinstance(o.filled_quantity,(int,float)) and not isinstance(o.filled_quantity,bool)
                       and _m.isfinite(o.filled_quantity) and o.filled_quantity>=0
                       and o.order_type in (OrderType.BUY, OrderType.COVER,
                                            OrderType.SELL, OrderType.SHORT)
                       and not (isinstance(o.order_quantity,(int,float)) and o.filled_quantity>o.order_quantity))
            volumes = [o.filled_quantity for o in period_orders if _vok(o)]
            period_orders = [o for o in period_orders if _vok(o)]
            _bad_n=_elig-len(period_orders)
            if not period_orders:
                # 成交量全坏:保留 eligible/bad/coverage,不得清零冒充无样本
                _empty = self._empty_volume_analysis(period.value)
                _empty.eligible_count = _elig
                _empty.bad_count = _bad_n
                _empty.coverage = 0.0
                return _empty
            total_volume = sum(volumes)

            # 5. 计算成交量统计
            avg_volume = statistics.mean(volumes) if volumes else 0
            max_volume = max(volumes) if volumes else 0
            min_volume = min(volumes) if volumes else 0
            volume_std = statistics.stdev(volumes) if len(volumes) > 1 else None

            # 6. 分类买卖成交量
            buy_orders = [o for o in period_orders if o.order_type in (OrderType.BUY, OrderType.COVER)]
            sell_orders = [o for o in period_orders if o.order_type in (OrderType.SELL, OrderType.SHORT)]

            buy_volume = sum(o.filled_quantity for o in buy_orders)
            sell_volume = sum(o.filled_quantity for o in sell_orders)

            # 7. 计算买卖比例
            buy_sell_ratio = buy_volume/sell_volume if sell_volume>0 else None

            # 8. 生成分析结果
            analysis = VolumeAnalysis(
                period=period.value,
                total_volume=total_volume,
                avg_volume_per_order=avg_volume,
                max_volume=max_volume,
                min_volume=min_volume,
                volume_std=volume_std,
                buy_volume=buy_volume,
                sell_volume=sell_volume,
                buy_sell_ratio=buy_sell_ratio,
                eligible_count=_elig, bad_count=_bad_n,
                coverage=(_elig-_bad_n)/_elig if _elig else 0.0
            )

            logger.info(f"成交量分析完成: {analysis.to_dict()}")
            return analysis

        except Exception as e:
            logger.error(f"分析成交量异常: {e}"); raise

    def analyze_order_efficiency(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                              start_time: Optional[datetime] = None,
                              end_time: Optional[datetime] = None, _orders=None) -> OrderEfficiencyAnalysis:
        """分析订单效率"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始分析订单效率: {period.value}")

            # 1. 获取订单执行分析
            execution_analysis = self.analyze_order_execution(period, start_time, end_time, _orders=_orders)
            if execution_analysis.total_orders==0:
                return self._empty_efficiency_analysis(period.value)

            # 2. 获取滑点分析
            slippage_analysis = self.analyze_slippage(period, start_time, end_time, _orders=_orders)

            # 3. 计算成交效率（成交率）:NaN/越界=未评估不进加权
            _missing = []
            fill_efficiency = _oa_finite(
                execution_analysis.fill_rate, 0.0, 1.0)
            if fill_efficiency is None:
                _missing.append('fill_rate')

            # 4. 计算成本效率（基于滑点）:assessed须严格True
            _abs_slip = _oa_finite(
                getattr(slippage_analysis, 'avg_abs_slippage', None), 0.0)
            if _oa_is_assessed(slippage_analysis) and _abs_slip is not None:
                cost_efficiency = max(0, 1 - _abs_slip * 10)
            else:
                cost_efficiency = None; _missing.append('slippage')
            _avg_exec = _oa_finite(
                execution_analysis.avg_execution_time, 0.0)
            if _avg_exec is not None:
                time_efficiency = min(1.0, max(0, 1 - _avg_exec / 300))
            else:
                time_efficiency = None; _missing.append('execution_time')
            def _cov_of(_a):
                # 缺失/bool/非有限coverage按0 fail-closed,钳制[0,1]
                _v = getattr(_a, 'coverage', 0.0)
                if isinstance(_v, bool) or not isinstance(_v, (int, float)):
                    return 0.0
                import math as _mm
                return min(1.0, max(0.0, float(_v))) if _mm.isfinite(_v) else 0.0
            _cov = min(_cov_of(execution_analysis), _cov_of(slippage_analysis))
            _elig = int(getattr(slippage_analysis, 'eligible_count', 0) or 0)
            _bad = int(getattr(slippage_analysis, 'bad_count', 0) or 0)
            if _cov < 0.5:
                _missing.append('coverage')
            if _missing:
                return OrderEfficiencyAnalysis(
                    period=period.value, efficiency_score=None,
                    fill_efficiency=fill_efficiency, cost_efficiency=cost_efficiency,
                    time_efficiency=time_efficiency, overall_rating="未评估",
                    assessed=False, missing_components=tuple(_missing),
                    coverage=_cov, eligible_count=_elig, bad_count=_bad,
                    degraded=True)
            efficiency_score = (fill_efficiency * 0.4 +
                             cost_efficiency * 0.3 +
                             time_efficiency * 0.3)

            # 7. 评定等级
            if efficiency_score >= 0.9:
                overall_rating = "优秀"
            elif efficiency_score >= 0.8:
                overall_rating = "良好"
            elif efficiency_score >= 0.7:
                overall_rating = "中等"
            elif efficiency_score >= 0.6:
                overall_rating = "较差"
            else:
                overall_rating = "差"

            # 8. 生成分析结果
            analysis = OrderEfficiencyAnalysis(
                period=period.value,
                efficiency_score=efficiency_score,
                fill_efficiency=fill_efficiency,
                cost_efficiency=cost_efficiency,
                time_efficiency=time_efficiency,
                overall_rating=overall_rating, assessed=True,
                coverage=_cov, eligible_count=_elig, bad_count=_bad,
                degraded=_cov < 0.9
            )

            logger.info(f"订单效率分析完成: {analysis.to_dict()}")
            return analysis

        except Exception as e:
            logger.error(f"分析订单效率异常: {e}"); raise

    def generate_comprehensive_report(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                                    start_time: Optional[datetime] = None,
                                    end_time: Optional[datetime] = None) -> Dict[str, Any]:
        """生成综合分析报告"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始生成综合分析报告: {period.value}")

            # 1. 固定窗口单次取数:此前5次全量分页且窗口漂移,分项样本不一致
            _st, _et = self._get_period_range(period, start_time, end_time)
            _orders = self._query_orders_paged(_st, _et)
            execution_analysis = self.analyze_order_execution(period, _st, _et, _orders=_orders)
            slippage_analysis = self.analyze_slippage(period, _st, _et, _orders=_orders)
            volume_analysis = self.analyze_volume(period, _st, _et, _orders=_orders)
            efficiency_analysis = self.analyze_order_efficiency(period, _st, _et, _orders=_orders)

            # 2. 生成综合报告
            _deg = any(_oa_analysis_degraded(a) for a in (execution_analysis,slippage_analysis,volume_analysis,efficiency_analysis))
            report = {
                'success': True, 'degraded': _deg, 'assessed': not _deg,
                'report_time': datetime.now().isoformat(),
                'period': period.value,
                'execution_analysis': execution_analysis.to_dict(),
                'slippage_analysis': slippage_analysis.to_dict(),
                'volume_analysis': volume_analysis.to_dict(),
                'efficiency_analysis': efficiency_analysis.to_dict(),
                'summary': {
                    'total_orders': execution_analysis.total_orders,
                    'fill_rate': execution_analysis.fill_rate,
                    'avg_slippage': slippage_analysis.avg_slippage,
                    'efficiency_score': efficiency_analysis.efficiency_score,
                    'overall_rating': efficiency_analysis.overall_rating
                },
                'recommendations': self._generate_recommendations(
                    execution_analysis,
                    slippage_analysis,
                    efficiency_analysis
                )
            }

            logger.info(f"综合分析报告生成完成")
            return report

        except Exception as e:
            logger.error(f"生成综合分析报告异常: {e}")
            return {'success':False,'error':str(e)}

    @staticmethod
    def _coerce_period(period) -> AnalysisPeriod:
        """周期归一:枚举或其值字符串;未知值拒绝,不得静默变 DAY。"""
        if isinstance(period, AnalysisPeriod):
            return period
        if isinstance(period, str):
            try:
                return AnalysisPeriod(period.strip().lower())
            except ValueError:
                raise ValueError(f'未知分析周期: {period!r}') from None
        raise ValueError(f'未知分析周期: {period!r}')

    def _get_period_range(self, period, start_time: Optional[datetime] = None,
                          end_time: Optional[datetime] = None) -> Tuple[datetime, datetime]:
        """获取时间范围。CUSTOM 须显式起止,拒绝静默变 1 天;
        固定周期单边显式时以显式端为锚补另一端。"""
        period = self._coerce_period(period)
        for _t in (start_time, end_time):
            if _t is not None and not isinstance(_t, datetime):
                raise ValueError(f'分析起止须为 datetime: {_t!r}')
        if period is AnalysisPeriod.CUSTOM:
            if start_time is None or end_time is None:
                raise ValueError(
                    'CUSTOM 周期须显式 start_time/end_time,拒绝静默变1天')
        else:
            _delta = {
                AnalysisPeriod.HOUR: timedelta(hours=1),
                AnalysisPeriod.DAY: timedelta(days=1),
                AnalysisPeriod.WEEK: timedelta(weeks=1),
                AnalysisPeriod.MONTH: timedelta(days=30),
            }[period]
            if start_time is None and end_time is None:
                end_time = datetime.now()
                start_time = end_time - _delta
            elif start_time is None:
                start_time = end_time - _delta
            elif end_time is None:
                end_time = datetime.now()
        try:
            _inverted = start_time > end_time
        except TypeError:
            raise ValueError('分析起止时区口径不一致') from None
        if _inverted:
            raise ValueError(f'分析 start_time 晚于 end_time: {start_time} > {end_time}')
        return start_time, end_time

    def _empty_execution_analysis(self, period: str) -> OrderExecutionAnalysis:
        """空执行分析"""
        return OrderExecutionAnalysis(
            period=period,
            total_orders=0,
            filled_orders=0,
            cancelled_orders=0,
            rejected_orders=0,
            fill_rate=None,
            avg_execution_time=None,
            avg_fill_ratio=None,
            total_value=0,
            filled_value=0,
            total_commission=0,
            avg_order_value=None,
            avg_fill_value=None,
            eligible_count=0, bad_count=0, coverage=0.0
        )

    def _empty_slippage_analysis(self, period: str) -> SlippageAnalysis:
        """空滑点分析"""
        return SlippageAnalysis(
            period=period,
            avg_slippage=None,
            max_slippage=None,
            min_slippage=None,
            slippage_std=None,
            positive_slippage_count=0,
            negative_slippage_count=0,
            avg_positive_slippage=None,
            avg_negative_slippage=None,
            eligible_count=0, bad_count=0, coverage=0.0
        )

    def _empty_volume_analysis(self, period: str) -> VolumeAnalysis:
        """空成交量分析"""
        return VolumeAnalysis(
            period=period,
            total_volume=0,
            avg_volume_per_order=None,
            max_volume=None,
            min_volume=None,
            volume_std=None,
            buy_volume=0,
            sell_volume=0,
            buy_sell_ratio=None,
            eligible_count=0, bad_count=0, coverage=0.0
        )

    def _empty_efficiency_analysis(self, period: str) -> OrderEfficiencyAnalysis:
        """空效率分析"""
        return OrderEfficiencyAnalysis(
            period=period,
            efficiency_score=None,
            fill_efficiency=None,
            cost_efficiency=None,
            time_efficiency=None,
            overall_rating="无数据", assessed=False,
            missing_components=('orders',),
            coverage=0.0, eligible_count=0, bad_count=0, degraded=True
        )

    def _generate_recommendations(self, execution_analysis: OrderExecutionAnalysis,
                               slippage_analysis: SlippageAnalysis,
                               efficiency_analysis: OrderEfficiencyAnalysis) -> List[str]:
        """生成建议"""
        recommendations = []

        if _oa_finite(execution_analysis.fill_rate, 0.0, 1.0) is None:
            recommendations.append("无订单样本,执行情况未评估")
        elif execution_analysis.fill_rate < 0.8:
            recommendations.append("成交率较低，建议检查订单价格设置和市场流动性")

        # 基于滑点的建议
        if _oa_is_assessed(slippage_analysis) and (_oa_finite(slippage_analysis.avg_slippage) is not None and abs(slippage_analysis.avg_slippage) > 0.001):
            recommendations.append("平均滑点较大，建议优化订单执行策略")

        # 基于效率的建议
        if _oa_finite(efficiency_analysis.efficiency_score, 0.0, 1.0) is not None and efficiency_analysis.efficiency_score < 0.7:
            recommendations.append("订单效率较低，建议优化订单参数和执行时机")

        # 基于执行时间的建议
        if _oa_finite(execution_analysis.avg_execution_time, 0.0) is not None and execution_analysis.avg_execution_time > 10:
            recommendations.append("平均执行时间较长，建议优化交易接口连接")

        if not recommendations:
            recommendations.append("订单执行情况良好，继续保持" if _oa_finite(execution_analysis.fill_rate, 0.0, 1.0) is not None else "无数据,未评估")

        return recommendations

    def analyze_by_asset_type(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                             start_time: Optional[datetime] = None,
                             end_time: Optional[datetime] = None, _orders=None) -> Dict[str, OrderExecutionAnalysis]:
        """按资产类型分析订单执行"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始按资产类型分析订单执行: {period.value}")

            # 1. 确定时间范围
            start_time, end_time = self._get_period_range(period, start_time, end_time)

            # 2. 查询订单
            orders = _orders if _orders is not None else self._query_orders_paged(start_time, end_time)

            # 3. 过滤时间范围内的订单
            period_orders = [o for o in orders if start_time <= o.create_time <= end_time]

            if not period_orders:
                logger.warning("时间范围内没有订单")
                return {}  # 空dict=无资产数据,调用方判空;不得混入assessed键冒充资产

            # 4. 按资产类型分组(资产缺失归unknown桶披露,不崩不丢)
            asset_orders = defaultdict(list)
            for order in period_orders:
                _at = getattr(order, 'asset_type', None)
                _at = getattr(_at, 'value', _at)
                _key = _at.strip().lower() if isinstance(_at, str) \
                    and _at.strip() else 'unknown'
                asset_orders[_key].append(order)

            # 5. 对每种资产类型进行分析(内含身份键去重,防双计)
            analyses = {}
            for asset_type, orders_list in asset_orders.items():
                analysis = self._analyze_orders_for_asset(
                    orders_list, period.value, asset_type)
                analyses[asset_type] = analysis

            logger.info(f"按资产类型分析完成: {len(analyses)} 种资产类型")
            return analyses

        except Exception as e:
            logger.error(f"按资产类型分析订单执行异常: {e}")
            raise

    def _analyze_orders_for_asset(self, orders: List[Order], period: str, asset_type: str) -> OrderExecutionAnalysis:
        """分析特定资产类型的订单"""
        if not orders:
            return self._empty_execution_analysis(period)

        _eligible = len(orders)
        orders, _dup_n = self._dedup_orders(orders)
        if not orders:
            _empty = self._empty_execution_analysis(period)
            _empty.eligible_count = _eligible
            _empty.bad_count = _eligible
            _empty.coverage = 0.0
            return _empty
        total_orders = len(orders)
        filled_orders = len([o for o in orders if o.order_status == OrderStatus.FILLED])
        cancelled_orders = len([o for o in orders if o.order_status == OrderStatus.CANCELLED])
        rejected_orders = len([o for o in orders if o.order_status == OrderStatus.REJECTED])

        fill_rate = filled_orders / total_orders if total_orders > 0 else 0

        execution_times = [
            _t for order in orders if order.execute_time and order.create_time
            for _t in [(order.execute_time - order.create_time).total_seconds()]
            if _t >= 0
        ]

        avg_execution_time = statistics.mean(execution_times) if execution_times else None  # 无样本未评估不报假0

        import math as _m
        def _ok(v, lo=0.0, hi=None):
            return isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) and v>=lo and (hi is None or v<=hi)
        def _ratio(o):
            if _ok(o.filled_quantity) and _ok(o.order_quantity) and o.order_quantity>0 and o.filled_quantity<=o.order_quantity:
                return o.filled_quantity/o.order_quantity
            return None
        fill_ratios = [_ratio(o) for o in orders if _ratio(o) is not None and o.filled_quantity>0]
        avg_fill_ratio = statistics.mean(fill_ratios) if fill_ratios else None
        _bad = sum(1 for o in orders if self._order_identity(o) is None or not (_ok(o.total_value) and _ok(o.filled_value) and _ok(o.commission) and _ratio(o) is not None))
        total_value = sum(o.total_value for o in orders if _ok(o.total_value))
        filled_value = sum(o.filled_value for o in orders if _ok(o.filled_value))
        total_commission = sum(o.commission for o in orders if _ok(o.commission))

        avg_order_value = total_value / total_orders if total_orders > 0 else 0
        _n=len([o for o in orders if _ok(o.filled_quantity) and o.filled_quantity>0]); avg_fill_value = filled_value/_n if _n else None

        return OrderExecutionAnalysis(
            period=period,
            total_orders=total_orders,
            filled_orders=filled_orders,
            cancelled_orders=cancelled_orders,
            rejected_orders=rejected_orders,
            fill_rate=fill_rate,
            avg_execution_time=avg_execution_time,
            avg_fill_ratio=avg_fill_ratio,
            total_value=total_value,
            filled_value=filled_value,
            total_commission=total_commission,
            avg_order_value=avg_order_value,
            avg_fill_value=avg_fill_value,
            eligible_count=_eligible, bad_count=_bad + _dup_n,
            coverage=((_eligible - _bad - _dup_n) / _eligible
                      if _eligible else 0.0)
        )

    def compare_asset_performance(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                                start_time: Optional[datetime] = None,
                                end_time: Optional[datetime] = None, _orders=None) -> Dict[str, Any]:
        """对比不同资产类型的性能"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始对比资产类型性能: {period.value}")

            # 1. 获取按资产类型的分析
            asset_analyses = self.analyze_by_asset_type(period, start_time, end_time, _orders=_orders)

            if not asset_analyses:
                logger.warning("没有资产类型数据")
                return {'assessed': False, 'sample_count': 0}

            # 2. 提取关键指标
            comparison = {
                'period': period.value,
                'asset_types': list(asset_analyses.keys()),
                'metrics': {
                    'fill_rate': {asset: analysis.fill_rate for asset, analysis in asset_analyses.items()},
                    'avg_execution_time': {asset: analysis.avg_execution_time for asset, analysis in asset_analyses.items()},
                    'total_orders': {asset: analysis.total_orders for asset, analysis in asset_analyses.items()},
                    'total_value': {asset: analysis.total_value for asset, analysis in asset_analyses.items()},
                    'avg_fill_ratio': {asset: analysis.avg_fill_ratio for asset, analysis in asset_analyses.items()}
                },
                'rankings': self._calculate_rankings(asset_analyses)
            }

            logger.info(f"资产类型性能对比完成")
            return comparison

        except Exception as e:
            logger.error(f"对比资产类型性能异常: {e}")
            return {'error': str(e), 'assessed': False}

    def _calculate_rankings(self, asset_analyses: Dict[str, OrderExecutionAnalysis]) -> Dict[str, Any]:
        """计算资产类型排名;无样本(None指标/0订单)不排名,best=None。"""
        rankings = {}
        _fr = [(a, x) for a, x in asset_analyses.items()
               if getattr(x, 'fill_rate', None) is not None
               and getattr(x, 'total_orders', 0) > 0]
        rankings['fill_rate'] = [a for a, _ in sorted(
            _fr, key=lambda x: x[1].fill_rate, reverse=True)]
        _et = [(a, x) for a, x in asset_analyses.items()
               if getattr(x, 'avg_execution_time', None) is not None
               and getattr(x, 'total_orders', 0) > 0]
        rankings['execution_time'] = [a for a, _ in sorted(
            _et, key=lambda x: x[1].avg_execution_time)]
        _to = [(a, x) for a, x in asset_analyses.items()
               if getattr(x, 'total_orders', 0) > 0]
        rankings['total_orders'] = [a for a, _ in sorted(
            _to, key=lambda x: x[1].total_orders, reverse=True)]
        rankings['best_performing_asset'] = (
            rankings['fill_rate'][0] if rankings['fill_rate'] else None)
        rankings['most_active_asset'] = (
            rankings['total_orders'][0] if rankings['total_orders'] else None)
        return rankings

    def generate_multi_asset_report(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                                  start_time: Optional[datetime] = None,
                                  end_time: Optional[datetime] = None) -> Dict[str, Any]:
        """生成多资产综合分析报告"""
        try:
            period = self._coerce_period(period)
            logger.info(f"开始生成多资产综合分析报告: {period.value}")

            # 1. 固定窗口单次取数(此前7次全量分页)
            _st, _et = self._get_period_range(period, start_time, end_time)
            _orders = self._query_orders_paged(_st, _et)
            execution_analysis = self.analyze_order_execution(period, _st, _et, _orders=_orders)
            slippage_analysis = self.analyze_slippage(period, _st, _et, _orders=_orders)
            volume_analysis = self.analyze_volume(period, _st, _et, _orders=_orders)
            efficiency_analysis = self.analyze_order_efficiency(period, _st, _et, _orders=_orders)

            # 2. 按资产类型分析
            asset_analyses = self.analyze_by_asset_type(period, _st, _et, _orders=_orders)

            # 3. 资产类型对比
            asset_comparison = self.compare_asset_performance(period, _st, _et, _orders=_orders)

            # 4. 生成综合报告
            _deg = any(_oa_analysis_degraded(a) for a in (execution_analysis,slippage_analysis,volume_analysis,efficiency_analysis)) or not asset_analyses
            report = {
                'success': True, 'degraded': _deg, 'assessed': not _deg,
                'report_time': datetime.now().isoformat(),
                'period': period.value,
                'overall_analysis': {
                    'execution_analysis': execution_analysis.to_dict(),
                    'slippage_analysis': slippage_analysis.to_dict(),
                    'volume_analysis': volume_analysis.to_dict(),
                    'efficiency_analysis': efficiency_analysis.to_dict()
                },
                'asset_type_analysis': {
                    asset_type: analysis.to_dict()
                    for asset_type, analysis in asset_analyses.items()
                },
                'asset_comparison': asset_comparison,
                'summary': {
                    'total_orders': execution_analysis.total_orders,
                    'asset_types_count': len(asset_analyses),
                    'fill_rate': execution_analysis.fill_rate,
                    'avg_slippage': slippage_analysis.avg_slippage,
                    'efficiency_score': efficiency_analysis.efficiency_score,
                    'overall_rating': efficiency_analysis.overall_rating,
                    'best_performing_asset': asset_comparison.get('rankings', {}).get('fill_rate', [None])[0] if asset_comparison.get('rankings') and asset_comparison['rankings'].get('fill_rate') else None,
                    'most_active_asset': asset_comparison.get('rankings', {}).get('total_orders', [None])[0] if asset_comparison.get('rankings') and asset_comparison['rankings'].get('fill_rate') else None
                },
                'recommendations': self._generate_multi_asset_recommendations(
                    execution_analysis,
                    slippage_analysis,
                    efficiency_analysis,
                    asset_analyses
                )
            }

            logger.info(f"多资产综合分析报告生成完成")
            return report

        except Exception as e:
            logger.error(f"生成多资产综合分析报告异常: {e}")
            return {'error': str(e), 'assessed': False}

    def _generate_multi_asset_recommendations(self, execution_analysis: OrderExecutionAnalysis,
                                             slippage_analysis: SlippageAnalysis,
                                             efficiency_analysis: OrderEfficiencyAnalysis,
                                             asset_analyses: Dict[str, OrderExecutionAnalysis]) -> List[str]:
        """生成多资产建议"""
        recommendations = []

        if _oa_finite(execution_analysis.fill_rate, 0.0, 1.0) is None:
            recommendations.append("无订单样本,整体执行未评估")
        elif execution_analysis.fill_rate < 0.8:
            recommendations.append("整体成交率较低，建议检查订单价格设置和市场流动性")

        # 基于整体滑点的建议
        if _oa_is_assessed(slippage_analysis) and (_oa_finite(slippage_analysis.avg_slippage) is not None and abs(slippage_analysis.avg_slippage) > 0.001):
            recommendations.append("整体平均滑点较大，建议优化订单执行策略")

        # 基于整体效率的建议
        if _oa_finite(efficiency_analysis.efficiency_score, 0.0, 1.0) is not None and efficiency_analysis.efficiency_score < 0.7:
            recommendations.append("整体订单效率较低，建议优化订单参数和执行时机")

        # 基于资产类型差异的建议
        if asset_analyses:
            fill_rates = [_oa_finite(a.fill_rate, 0.0, 1.0) for a in asset_analyses.values() if _oa_finite(getattr(a, 'fill_rate', None), 0.0, 1.0) is not None]
            if fill_rates and max(fill_rates) - min(fill_rates) > 0.3:
                recommendations.append("不同资产类型的成交率差异较大，建议针对特定资产类型优化策略")

            execution_times = [_oa_finite(analysis.avg_execution_time, 0.0) for analysis in asset_analyses.values()
                               if _oa_finite(getattr(analysis,'avg_execution_time',None), 0.0) is not None]
            if len(execution_times) >= 2 and max(execution_times) - min(execution_times) > 5:
                recommendations.append("不同资产类型的执行时间差异较大，建议检查特定资产类型的交易接口性能")

        # 基于执行时间的建议
        if _oa_finite(execution_analysis.avg_execution_time, 0.0) is not None and execution_analysis.avg_execution_time > 10:
            recommendations.append("平均执行时间较长，建议优化交易接口连接")

        if not recommendations:
            recommendations.append(
                "订单执行情况良好，继续保持"
                if _oa_finite(execution_analysis.fill_rate, 0.0, 1.0)
                is not None else "无数据,未评估")

        return recommendations

    def export_report_to_json(self, report: Dict[str, Any], file_path: str) -> bool:
        """导出报告到JSON文件;空/错误报告显式失败不写文件"""
        _err = _report_exportable(report)
        if _err:
            self.last_export_error = _err
            logger.error(f"空/未评估报告拒绝导出JSON: {_err}")
            return False
        try:
            # 先 allow_nan=False 全序列化(NaN/不可序列化在此失败),
            # 再 tmp+replace 原子落盘,不留半截文件冒充导出成功
            _text = json.dumps(report, ensure_ascii=False, indent=2,
                               allow_nan=False)
            _atomic_write_text(file_path, _text)
            logger.info(f"报告已导出到: {file_path}")
            return True
        except Exception as e:
            logger.error(f"导出报告失败: {e}")
            return False

    def generate_execution_chart(self, report: Dict[str, Any], chart_type: str = 'bar') -> Optional[str]:
        """生成订单执行图表"""
        try:
            chart_type = str(chart_type).strip().lower()
            if chart_type not in {'bar','pie'}:
                logger.warning(f'未知图表类型拒绝空白图报成功: {chart_type}'); return None
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import os

            logger.info("开始生成订单执行图表")

            values = _chart_section(
                report, 'execution_analysis',
                ('total_orders', 'filled_orders', 'cancelled_orders',
                 'rejected_orders'), lo=0, integer=True)
            if values is None or values[0] <= 0 \
                    or sum(values[1:]) > values[0]:
                logger.warning("订单执行分析数据缺失/非法/勾稽不符,拒绝出图")
                return None
            if chart_type == 'pie' and sum(values[1:]) <= 0:
                logger.warning("饼图分量全零拒绝出图")
                return None

            fig, ax = plt.subplots(figsize=(12, 6))
            categories = ['Total Orders', 'Filled', 'Cancelled', 'Rejected']

            colors = ['#2ecc71', '#3498db', '#e74c3c', '#f39c12']

            if chart_type == 'bar':
                bars = ax.bar(categories, values, color=colors)
                ax.set_title('Order Execution Status', fontsize=14, fontweight='bold')
                ax.set_ylabel('Number of Orders', fontsize=12)

                for bar in bars:
                    height = bar.get_height()
                    ax.text(bar.get_x() + bar.get_width() / 2., height,
                           f'{int(height)}',
                           ha='center', va='bottom', fontsize=10)

            elif chart_type == 'pie':
                ax.pie(values[1:], labels=categories[1:], autopct='%1.1f%%', colors=colors[1:])
                ax.set_title('Order Execution Ratio', fontsize=14, fontweight='bold')

            plt.tight_layout()

            charts_dir = 'charts'
            if not os.path.exists(charts_dir):
                os.makedirs(charts_dir)

            file_path = os.path.join(charts_dir, f"order_execution_{datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+__import__('uuid').uuid4().hex[:8]}.png")
            plt.savefig(file_path, dpi=300, bbox_inches='tight')
            plt.close(fig)

            logger.info(f"订单执行图表生成成功: {file_path}")
            return file_path

        except Exception as e:
            logger.error(f"生成订单执行图表失败: {e}")
            try:
                import matplotlib.pyplot as _plt; _plt.close('all')
            except Exception:
                pass
            return None

    def generate_slippage_chart(self, report: Dict[str, Any], chart_type: str = 'line') -> Optional[str]:
        """生成滑点分析图表"""
        try:
            chart_type = str(chart_type).strip().lower()
            if chart_type not in {'line','bar'}:
                logger.warning(f'未知图表类型拒绝空白图报成功: {chart_type}'); return None
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import os

            logger.info("开始生成滑点分析图表")

            _raw = _chart_section(
                report, 'slippage_analysis',
                ('avg_slippage', 'max_slippage', 'min_slippage'))
            if _raw is None or not (_raw[2] <= _raw[0] <= _raw[1]):
                logger.warning("滑点分析数据缺失/非法/排序不符,拒绝出图")
                return None

            fig, ax = plt.subplots(figsize=(12, 6))
            categories = ['Avg Slippage', 'Max Slippage', 'Min Slippage']
            values = [_v * 100 for _v in _raw]

            if chart_type == 'line':
                ax.plot(categories, values, marker='o', linewidth=2, markersize=10, color='#3498db')
                ax.fill_between(categories, values, alpha=0.3, color='#3498db')
                ax.set_title('Slippage Analysis', fontsize=14, fontweight='bold')
                ax.set_ylabel('Slippage (%)', fontsize=12)
                ax.grid(True, alpha=0.3)

                for i, (cat, val) in enumerate(zip(categories, values)):
                    ax.text(i, val, f'{val:.4f}%', ha='center', va='bottom', fontsize=10)

            elif chart_type == 'bar':
                colors = ['#e74c3c' if val > 0 else '#2ecc71' for val in values]
                bars = ax.bar(categories, values, color=colors)
                ax.set_title('Slippage Analysis', fontsize=14, fontweight='bold')
                ax.set_ylabel('Slippage (%)', fontsize=12)
                ax.axhline(y=0, color='black', linestyle='-', linewidth=0.5)

                for bar in bars:
                    height = bar.get_height()
                    ax.text(bar.get_x() + bar.get_width() / 2., height,
                           f'{height:.4f}%',
                           ha='center', va='bottom' if height > 0 else 'top', fontsize=10)

            plt.tight_layout()

            charts_dir = 'charts'
            if not os.path.exists(charts_dir):
                os.makedirs(charts_dir)

            file_path = os.path.join(charts_dir, f"slippage_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+__import__('uuid').uuid4().hex[:8]}.png")
            plt.savefig(file_path, dpi=300, bbox_inches='tight')
            plt.close(fig)

            logger.info(f"滑点分析图表生成成功: {file_path}")
            return file_path

        except Exception as e:
            logger.error(f"生成滑点分析图表失败: {e}")
            try:
                import matplotlib.pyplot as _plt; _plt.close('all')
            except Exception:
                pass
            return None

    def generate_volume_chart(self, report: Dict[str, Any], chart_type: str = 'bar') -> Optional[str]:
        """生成成交量分析图表"""
        try:
            chart_type = str(chart_type).strip().lower()
            if chart_type not in {'bar'}:
                logger.warning(f'未知图表类型拒绝空白图报成功: {chart_type}'); return None
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import os

            logger.info("开始生成成交量分析图表")

            values = _chart_section(
                report, 'volume_analysis',
                ('total_volume', 'avg_volume_per_order', 'max_volume',
                 'min_volume', 'buy_volume', 'sell_volume'), lo=0)
            if values is None or values[0] <= 0 \
                    or not (values[3] <= values[1] <= values[2]) \
                    or values[4] + values[5] <= 0 \
                    or values[4] + values[5] > values[0] + 1e-6:
                logger.warning("成交量分析数据缺失/非法/勾稽不符,拒绝出图")
                return None
            buy_volume, sell_volume = values[4], values[5]
            values = values[:4]

            fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 6))
            categories = ['Total Volume', 'Avg Volume', 'Max Volume', 'Min Volume']

            colors = ['#3498db', '#2ecc71', '#e74c3c', '#f39c12']

            bars = ax1.bar(categories, values, color=colors)
            ax1.set_title('Volume Statistics', fontsize=14, fontweight='bold')
            ax1.set_ylabel('Volume', fontsize=12)
            ax1.tick_params(axis='x', rotation=45)

            for bar in bars:
                height = bar.get_height()
                ax1.text(bar.get_x() + bar.get_width() / 2., height,
                        f'{int(height)}',
                        ha='center', va='bottom', fontsize=10)

            ax2.pie([buy_volume, sell_volume], labels=['Buy Volume', 'Sell Volume'],
                   autopct='%1.1f%%', colors=['#2ecc71', '#e74c3c'])
            ax2.set_title('Buy/Sell Volume Ratio', fontsize=14, fontweight='bold')

            plt.tight_layout()

            charts_dir = 'charts'
            if not os.path.exists(charts_dir):
                os.makedirs(charts_dir)

            file_path = os.path.join(charts_dir, f"volume_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+__import__('uuid').uuid4().hex[:8]}.png")
            plt.savefig(file_path, dpi=300, bbox_inches='tight')
            plt.close(fig)

            logger.info(f"成交量分析图表生成成功: {file_path}")
            return file_path

        except Exception as e:
            logger.error(f"生成成交量分析图表失败: {e}")
            try:
                import matplotlib.pyplot as _plt; _plt.close('all')
            except Exception:
                pass
            return None

    def generate_efficiency_chart(self, report: Dict[str, Any], chart_type: str = 'radar') -> Optional[str]:
        """生成订单效率图表"""
        try:
            chart_type = str(chart_type).strip().lower()
            if chart_type not in {'radar','bar'}:
                logger.warning(f'未知图表类型拒绝空白图报成功: {chart_type}'); return None
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import numpy as np
            import os

            logger.info("开始生成订单效率图表")

            _raw = _chart_section(
                report, 'efficiency_analysis',
                ('fill_efficiency', 'cost_efficiency', 'time_efficiency'),
                lo=0, hi=1)
            if _raw is None:
                logger.warning("效率分量缺失/未评估/越界,拒绝画假零图")
                return None
            efficiency_analysis = report['efficiency_analysis']
            _es_raw = efficiency_analysis.get('efficiency_score')
            if _es_raw is not None and (isinstance(_es_raw, bool)
                    or not isinstance(_es_raw, (int, float))
                    or _es_raw != _es_raw or not (0 <= _es_raw <= 1)):
                logger.warning("efficiency_score非法拒绝出图")
                return None

            fig, ax = plt.subplots(figsize=(10, 8))
            categories = ['Fill Efficiency', 'Cost Efficiency', 'Time Efficiency']
            values = [v * 100 for v in _raw]

            if chart_type == 'radar':
                N = len(categories)
                angles = [n / float(N) * 2 * np.pi for n in range(N)]
                values += values[:1]
                angles += angles[:1]

                ax = plt.subplot(111, polar=True)
                ax.plot(angles, values, 'o-', linewidth=2, color='#3498db')
                ax.fill(angles, values, alpha=0.25, color='#3498db')
                ax.set_xticks(angles[:-1])
                ax.set_xticklabels(categories, fontsize=12)
                ax.set_ylim(0, 100)
                ax.set_title('Order Efficiency Analysis', fontsize=14, fontweight='bold', pad=20)

                for angle, value in zip(angles[:-1], values[:-1]):
                    ax.text(angle, value + 5, f'{value:.1f}%', ha='center', va='center', fontsize=10)

            elif chart_type == 'bar':
                colors = ['#2ecc71', '#3498db', '#f39c12']
                bars = ax.bar(categories, values, color=colors)
                ax.set_title('Order Efficiency Analysis', fontsize=14, fontweight='bold')
                ax.set_ylabel('Efficiency (%)', fontsize=12)
                ax.set_ylim(0, 100)

                for bar in bars:
                    height = bar.get_height()
                    ax.text(bar.get_x() + bar.get_width() / 2., height,
                           f'{height:.1f}%',
                           ha='center', va='bottom', fontsize=10)

                _es = efficiency_analysis.get('efficiency_score')
                efficiency_score = _es * 100 if _es is not None else sum(values) / len(values)
                overall_rating = efficiency_analysis.get('overall_rating', 'No Data')
                ax.text(0.5, 0.95, f'Overall Efficiency: {efficiency_score:.1f}% ({overall_rating})',
                       transform=ax.transAxes, ha='center', va='top', fontsize=12,
                       bbox=dict(boxstyle='round', facecolor='wheat', alpha=0.5))

            plt.tight_layout()

            charts_dir = 'charts'
            if not os.path.exists(charts_dir):
                os.makedirs(charts_dir)

            file_path = os.path.join(charts_dir, f"efficiency_analysis_{datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+__import__('uuid').uuid4().hex[:8]}.png")
            plt.savefig(file_path, dpi=300, bbox_inches='tight')
            plt.close(fig)

            logger.info(f"订单效率图表生成成功: {file_path}")
            return file_path

        except Exception as e:
            logger.error(f"生成订单效率图表失败: {e}")
            try:
                import matplotlib.pyplot as _plt; _plt.close('all')
            except Exception:
                pass
            return None

    def export_report_with_charts(self, report: Dict[str, Any], file_path: str, format: str = 'pdf') -> bool:
        """导出带图表的报告"""
        try:
            import os
            from PIL import Image

            logger.info(f"开始导出带图表的报告: {file_path}")

            format = str(format).strip().lower()
            if format not in ('pdf', 'html'):
                logger.error(f"不支持的导出格式: {format}")
                return False
            execution_chart = self.generate_execution_chart(report)
            slippage_chart = self.generate_slippage_chart(report)
            volume_chart = self.generate_volume_chart(report)
            efficiency_chart = self.generate_efficiency_chart(report)
            _charts = [execution_chart, slippage_chart, volume_chart,
                       efficiency_chart]
            if not any(_charts):
                # 图表全失败:不写无图报告假报带图表导出成功/假零
                logger.error("图表全部生成失败,拒绝导出带图表报告")
                self.last_export_error = 'all_charts_failed'
                return False
            _chart_degraded = (None if all(_charts) else
                               f'charts_partial:{sum(1 for c in _charts if c)}/4')
            if _chart_degraded:
                logger.warning(f"图表部分失败披露: {_chart_degraded}")
                self.last_export_error = _chart_degraded

            if format == 'pdf':
                try:
                    from reportlab.lib.pagesizes import letter, A4
                    from reportlab.pdfgen import canvas
                    from reportlab.lib.units import inch
                    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
                    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle
                    from reportlab.lib import colors

                    doc = SimpleDocTemplate(file_path, pagesize=A4, rightMargin=72, leftMargin=72, topMargin=72, bottomMargin=18)
                    story = []
                    styles = getSampleStyleSheet()

                    title_style = ParagraphStyle(
                        'CustomTitle',
                        parent=styles['Heading1'],
                        fontSize=24,
                        textColor=colors.HexColor('#2c3e50'),
                        spaceAfter=30
                    )

                    heading_style = ParagraphStyle(
                        'CustomHeading',
                        parent=styles['Heading2'],
                        fontSize=16,
                        textColor=colors.HexColor('#34495e'),
                        spaceAfter=12
                    )

                    story.append(Paragraph("Order Analysis Report", title_style))
                    story.append(Spacer(1, 12))

                    report_time = report.get('report_time', 'Unknown')
                    period = report.get('period', 'Unknown')
                    story.append(Paragraph(f"Report Time: {report_time}", styles['Normal']))
                    story.append(Paragraph(f"Analysis Period: {period}", styles['Normal']))
                    story.append(Spacer(1, 24))

                    summary = report.get('summary', {})
                    story.append(Paragraph("Executive Summary", heading_style))

                    summary_data = [
                        ['Metric', 'Value'],
                        ['Total Orders', str(summary.get('total_orders', 'No Data'))],
                        ['Fill Rate', (_pct(summary.get('fill_rate')))],
                        ['Avg Slippage', (_pct(summary.get('avg_slippage'), 4))],
                        ['Efficiency Score', (_pct(summary.get('efficiency_score')))],
                        ['Overall Rating', summary.get('overall_rating', 'No Data')]
                    ]

                    summary_table = Table(summary_data, colWidths=[3*inch, 2*inch])
                    summary_table.setStyle(TableStyle([
                        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#3498db')),
                        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                        ('FONTSIZE', (0, 0), (-1, 0), 12),
                        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
                        ('GRID', (0, 0), (-1, -1), 1, colors.black)
                    ]))

                    story.append(summary_table)
                    story.append(Spacer(1, 24))

                    story.append(Paragraph("Chart Analysis", heading_style))

                    if execution_chart and os.path.exists(execution_chart):
                        img = Image(execution_chart, width=6*inch, height=3*inch)
                        story.append(img)
                        story.append(Spacer(1, 12))

                    if slippage_chart and os.path.exists(slippage_chart):
                        img = Image(slippage_chart, width=6*inch, height=3*inch)
                        story.append(img)
                        story.append(Spacer(1, 12))

                    if volume_chart and os.path.exists(volume_chart):
                        img = Image(volume_chart, width=6*inch, height=3*inch)
                        story.append(img)
                        story.append(Spacer(1, 12))

                    if efficiency_chart and os.path.exists(efficiency_chart):
                        img = Image(efficiency_chart, width=6*inch, height=4*inch)
                        story.append(img)
                        story.append(Spacer(1, 12))

                    if _chart_degraded:
                        story.append(Paragraph(f"Degraded: {_chart_degraded}",
                                               styles['Normal']))
                        story.append(Spacer(1, 12))
                    recommendations = report.get('recommendations', [])
                    if recommendations:
                        story.append(Paragraph("Recommendations", heading_style))
                        for i, rec in enumerate(recommendations, 1):
                            story.append(Paragraph(f"{i}. {rec}", styles['Normal']))
                            story.append(Spacer(1, 6))

                    doc.build(story)

                    logger.info(f"带图表的PDF报告导出成功: {file_path}")
                    return True

                except ImportError:
                    logger.warning("reportlab未安装，尝试使用其他方式导出")

            if format == 'html':
                import html as _html
                summary = {k: (_html.escape(str(v)) if isinstance(v,str) else v)
                           for k,v in (report.get('summary', {}) or {}).items()}
                recommendations = [_html.escape(str(r)) for r in (report.get('recommendations', []) or [])]
                report = {**report,
                          'report_time': _html.escape(str(report.get('report_time','Unknown'))),
                          'period': _html.escape(str(report.get('period','Unknown')))}

                html_content = f"""
                <!DOCTYPE html>
                <html>
                <head>
                    <meta charset="utf-8">
                    <title>Order Analysis Report</title>
                    <style>
                        body {{ font-family: Arial, sans-serif; margin: 20px; }}
                        h1 {{ color: #2c3e50; }}
                        h2 {{ color: #34495e; }}
                        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
                        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
                        th {{ background-color: #3498db; color: white; }}
                        tr:nth-child(even) {{ background-color: #f2f2f2; }}
                        .chart {{ margin: 20px 0; text-align: center; }}
                        img {{ max-width: 100%; height: auto; }}
                    </style>
                </head>
                <body>
                    <h1>Order Analysis Report</h1>
                    <p>Report Time: {report.get('report_time', 'Unknown')}</p>
                    <p>Analysis Period: {report.get('period', 'Unknown')}</p>
                    
                    <h2>Executive Summary</h2>
                    <table>
                        <tr><th>Metric</th><th>Value</th></tr>
                        <tr><td>Total Orders</td><td>{summary.get('total_orders', 'No Data')}</td></tr>
                        <tr><td>Fill Rate</td><td>{_pct(summary.get('fill_rate'))}</td></tr>
                        <tr><td>Avg Slippage</td><td>{_pct(summary.get('avg_slippage'), 4)}</td></tr>
                        <tr><td>Efficiency Score</td><td>{_pct(summary.get('efficiency_score'))}</td></tr>
                        <tr><td>Overall Rating</td><td>{summary.get('overall_rating', 'No Data')}</td></tr>
                    </table>
                    
                    <h2>Chart Analysis</h2>
                """

                if execution_chart and os.path.exists(execution_chart):
                    html_content += f'<div class="chart"><h3>Order Execution Status</h3><img src="{os.path.basename(execution_chart)}"></div>'

                if slippage_chart and os.path.exists(slippage_chart):
                    html_content += f'<div class="chart"><h3>Slippage Analysis</h3><img src="{os.path.basename(slippage_chart)}"></div>'

                if volume_chart and os.path.exists(volume_chart):
                    html_content += f'<div class="chart"><h3>Volume Analysis</h3><img src="{os.path.basename(volume_chart)}"></div>'

                if efficiency_chart and os.path.exists(efficiency_chart):
                    html_content += f'<div class="chart"><h3>Order Efficiency Analysis</h3><img src="{os.path.basename(efficiency_chart)}"></div>'

                if recommendations:
                    html_content += '<h2>Recommendations</h2><ul>'
                    for rec in recommendations:
                        html_content += f'<li>{rec}</li>'
                    html_content += '</ul>'

                if _chart_degraded:
                    html_content += f'<p>Degraded: {_chart_degraded}</p>'
                html_content += '</body></html>'

                _atomic_write_text(file_path, html_content)

                logger.info(f"带图表的HTML报告导出成功: {file_path}")
                return True

            logger.error(f"不支持的导出格式: {format}")
            return False

        except Exception as e:
            logger.error(f"导出带图表的报告失败: {e}")
            return False


    @staticmethod
    def _field(obj, name, default=None):
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    @classmethod
    def _identity_errors(cls, order_id, order, fills):
        """order/fill 身份互核:错单/错成交不得 assessed=True。
        核 order_id 与请求一致、account/stock_code 非空合法、
        逐 fill order_id 一致且 stock_code 与订单同标的
        (裸码/带后缀经 symbols_match,市场冲突拒绝)。"""
        _errs = []
        _req = str(order_id).strip() if order_id is not None else ''
        _oid = cls._field(order, 'order_id')
        if not _req or _oid is None or str(_oid).strip() != _req:
            _errs.append(f'order_id_mismatch:requested={_req!r} returned={_oid!r}')
        _acct = cls._field(order, 'account_id')
        if _acct is None or not str(_acct).strip():
            _errs.append('account_id_missing')
        _code = cls._field(order, 'stock_code')
        if _code is None or not str(_code).strip():
            _errs.append('stock_code_missing')
            _code = None
        else:
            try:
                from core.symbol_identity import identity_conflict as _ic
                if _ic([_code]):
                    _errs.append(f'stock_code_invalid:{_code!r}')
            except Exception:
                _errs.append(f'stock_code_unverifiable:{_code!r}')
        if fills is None:
            _errs.append('fills_unavailable')
            return _errs, []
        import inspect as _insp
        if _insp.iscoroutine(fills) or isinstance(fills, (str, bytes, dict)):
            _errs.append('fills_invalid_type')
            return _errs, []
        try:
            _fills = list(fills)  # generator 只消费一次,物化后回传调用方
        except Exception:
            _errs.append('fills_unavailable')
            return _errs, []
        from core.symbol_identity import symbols_match as _sm
        for _i, _f in enumerate(_fills):
            _foid = cls._field(_f, 'order_id')
            if _foid is None or str(_foid).strip() != _req:
                _errs.append(f'fill[{_i}]_order_id_mismatch:{_foid!r}')
            _fcode = cls._field(_f, 'stock_code')
            if _code is not None and (_fcode is None or not _sm(_fcode, _code)):
                _errs.append(f'fill[{_i}]_stock_code_mismatch:{_fcode!r}!={_code!r}')
            _facct = cls._field(_f, 'account_id')
            if _facct is not None and str(_facct).strip() and _acct is not None \
                    and str(_facct).strip() != str(_acct).strip():
                _errs.append(f'fill[{_i}]_account_id_mismatch:{_facct!r}')
        return _errs, _fills

    def analyze_order_path(self, order_id: str) -> Dict[str, Any]:
        """
        分析订单执行路径

        Args:
            order_id: 订单ID

        Returns:
            Dict[str, Any]: 订单执行路径分析
        """
        try:
            logger.info(f"开始分析订单执行路径: {order_id}")

            # 1. 获取订单
            order = self.repository.get_order(order_id)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return {'error': 'order_not_found', 'assessed': False}

            # 2. 获取成交记录
            fills = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True)
            _id_errs, fills = self._identity_errors(order_id, order, fills)
            if _id_errs:
                return {'error': 'order_identity_mismatch', 'assessed': False,
                        'degraded': True, 'order_id': order_id,
                        'identity_errors': _id_errs}

            # 3. 分析执行路径
            path_analysis = {
                'order_id': order_id,
                'account_id': self._field(order, 'account_id'),
                'stock_code': self._field(order, 'stock_code'),
                'assessed': True,
                'create_time': order.create_time.isoformat(),
                'submit_time': order.execute_time.isoformat() if order.execute_time else None,
                'completion_time': None,
                'total_duration': None,
                'submit_duration': None,
                'execution_duration': None,
                'status_changes': [],
                'fills': [],
                'path_stages': []
            }

            # 4. 计算时间
            if order.execute_time:
                submit_duration = (order.execute_time - order.create_time).total_seconds()
                path_analysis['submit_duration'] = submit_duration

            if fills:
                last_fill_time = max(fill.fill_time for fill in fills)
                path_analysis['completion_time'] = last_fill_time.isoformat()
                path_analysis['total_duration'] = (last_fill_time - order.create_time).total_seconds()

                if order.execute_time:
                    path_analysis['execution_duration'] = (last_fill_time - order.execute_time).total_seconds()

            # 5. 状态变化
            path_analysis['status_changes'].append({
                'status': 'PENDING',
                'time': order.create_time.isoformat()
            })

            if order.execute_time:
                path_analysis['status_changes'].append({
                    'status': 'SUBMITTED',
                    'time': order.execute_time.isoformat()
                })

            if order.order_status == OrderStatus.FILLED:
                path_analysis['status_changes'].append({
                    'status': 'FILLED',
                    'time': path_analysis['completion_time']
                })
            elif order.order_status == OrderStatus.CANCELLED:
                path_analysis['status_changes'].append({
                    'status': 'CANCELLED',
                    'time': order.update_time.isoformat()
                })
            elif order.order_status == OrderStatus.REJECTED:
                path_analysis['status_changes'].append({
                    'status': 'REJECTED',
                    'time': order.update_time.isoformat()
                })

            # 6. 成交记录
            for fill in fills:
                path_analysis['fills'].append({
                    'fill_id': fill.fill_id,
                    'fill_price': fill.fill_price,
                    'fill_quantity': fill.fill_quantity,
                    'fill_time': fill.fill_time.isoformat(),
                    'commission': fill.commission
                })

            # 7. 执行阶段
            if order.create_time:
                path_analysis['path_stages'].append({
                    'stage': '创建',
                    'time': order.create_time.isoformat(),
                    'duration': 0
                })

            if order.execute_time:
                path_analysis['path_stages'].append({
                    'stage': '提交',
                    'time': order.execute_time.isoformat(),
                    'duration': path_analysis['submit_duration']
                })

            if path_analysis['completion_time']:
                path_analysis['path_stages'].append({
                    'stage': '成交',
                    'time': path_analysis['completion_time'],
                    'duration': path_analysis['execution_duration']
                })

            logger.info(f"订单执行路径分析完成: {order_id}")
            return path_analysis

        except Exception as e:
            logger.error(f"分析订单执行路径失败: {e}")
            return {'error': str(e), 'assessed': False}

    def analyze_order_cost(self, order_id: str) -> Dict[str, Any]:
        """
        分析订单成本

        Args:
            order_id: 订单ID

        Returns:
            Dict[str, Any]: 订单成本分析
        """
        try:
            logger.info(f"开始分析订单成本: {order_id}")

            # 1. 获取订单
            order = self.repository.get_order(order_id)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return {'error': 'order_not_found', 'assessed': False}

            # 2. 获取成交记录
            fills = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True)
            _id_errs, fills = self._identity_errors(order_id, order, fills)
            if _id_errs:
                return {'error': 'order_identity_mismatch', 'assessed': False,
                        'degraded': True, 'order_id': order_id,
                        'identity_errors': _id_errs,
                        'cost_ratio': None, 'fills': []}

            # 3. 计算各项成本
            cost_analysis = {
                'order_id': order_id,
                'account_id': self._field(order, 'account_id'),
                'stock_code': self._field(order, 'stock_code'),
                'order_value': order.order_price * order.order_quantity,
                'filled_value': 0,
                'commission': 0,
                'slippage_cost': 0,
                'total_cost': 0,
                'cost_ratio': None, 'assessed': False,
                'fills': []
            }

            import math as _m
            _side0 = str(getattr(getattr(order,'order_type',None),'value',getattr(order,'order_type',''))).lower()
            if _side0 not in ('buy','cover','close_short','sell','short','close_long'):
                return {'error':'unknown_order_type','assessed':False,'order_id':order_id}
            if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v) or v<=0
                   for v in (order.order_price, order.order_quantity)):
                return {'error':'invalid_order_price_quantity','assessed':False,'order_id':order_id}
            _bad_fills = 0; _seen_fill_ids=set(); _cum_qty=0.0
            # 4. 计算成交成本
            for fill in fills:
                _fid=getattr(fill,'fill_id',None)
                if _fid is not None and str(_fid) in _seen_fill_ids:
                    _bad_fills+=1; continue
                if _fid is not None: _seen_fill_ids.add(str(_fid))
                if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not _m.isfinite(v)
                       for v in (fill.fill_price, fill.fill_quantity, fill.commission)) \
                        or fill.fill_price<=0 or fill.fill_quantity<=0 or fill.commission<0:
                    _bad_fills += 1; continue
                _cum_qty += float(fill.fill_quantity)
                if _cum_qty > float(order.order_quantity):
                    _bad_fills += 1
                fill_value = fill.fill_price * fill.fill_quantity
                cost_analysis['filled_value'] += fill_value
                cost_analysis['commission'] += fill.commission

                # 滑点按方向:买贵/卖贱才是不利成本,有利滑点单列不计成本
                _side = str(getattr(getattr(order,'order_type',None),'value',getattr(order,'order_type',''))).lower()
                _diff = (fill.fill_price - order.order_price) if _side in ('buy','cover','close_short') else (order.order_price - fill.fill_price)
                slippage = max(0.0, _diff) * fill.fill_quantity
                cost_analysis['slippage_cost'] += slippage
                cost_analysis['favorable_slippage'] = cost_analysis.get('favorable_slippage',0) + max(0.0,-_diff)*fill.fill_quantity

                cost_analysis['fills'].append({
                    'fill_id': fill.fill_id,
                    'fill_price': fill.fill_price,
                    'fill_quantity': fill.fill_quantity,
                    'fill_value': fill_value,
                    'commission': fill.commission,
                    'slippage': slippage
                })

            # 5. 计算总成本
            cost_analysis['total_cost'] = cost_analysis['commission'] + cost_analysis['slippage_cost']

            # 6. 计算成本比例
            cost_analysis['bad_fills'] = _bad_fills
            if cost_analysis['filled_value'] > 0 and _bad_fills == 0:
                cost_analysis['cost_ratio'] = cost_analysis['total_cost'] / cost_analysis['filled_value']
                cost_analysis['assessed'] = True
            elif _bad_fills:
                cost_analysis['degraded'] = True

            logger.info(f"订单成本分析完成: {order_id}")
            return cost_analysis

        except Exception as e:
            logger.error(f"分析订单成本失败: {e}")
            return {'error': str(e), 'assessed': False}

    def analyze_order_timing(self, period: AnalysisPeriod = AnalysisPeriod.DAY,
                           start_time: Optional[datetime] = None,
                           end_time: Optional[datetime] = None, _orders=None) -> Dict[str, Any]:
        """
        分析订单时间特征

        Args:
            period: 分析周期

        Returns:
            Dict[str, Any]: 订单时间分析
        """
        try:
            period = self._coerce_period(period)
            logger.info(f"开始分析订单时间特征: {period.value}")

            # 1. 确定时间范围
            start_time, end_time = self._get_period_range(period, start_time, end_time)

            # 2. 查询订单
            orders = _orders if _orders is not None else self._query_orders_paged(start_time, end_time)

            # 3. 过滤时间范围内的订单;create_time 非 datetime
            # 标坏不崩整批(iter221)
            _bad_time = 0
            period_orders = []
            for _o in orders:
                _ct = getattr(_o, 'create_time', None)
                if not isinstance(_ct, datetime):
                    _bad_time += 1
                    continue
                try:
                    if start_time <= _ct <= end_time:
                        period_orders.append(_o)
                except TypeError:
                    _bad_time += 1
            _eligible = len(period_orders) + _bad_time
            # 重复订单去重(iter221):同身份双计分布/等待时间虚增;
            # 重复计 bad 并披露 duplicate_count
            period_orders, _dup_n = self._dedup_orders(period_orders)

            if not period_orders:
                logger.warning("时间范围内没有订单")
                return {'assessed': False, 'sample_count': 0,
                        'eligible_count': _eligible,
                        'bad_count': _eligible,
                        'duplicate_count': _dup_n,
                        'coverage': 0.0,
                        'degraded': bool(_eligible)}

            # 4. 分析时间特征
            timing_analysis = {
                'period': period.value,
                'total_orders': len(period_orders),
                'hourly_distribution': {},
                'daily_distribution': {},
                'weekday_distribution': {},
                'submit_times': [],
                'execution_times': [],
                'waiting_times': []
            }
            _bad_n = _dup_n + _bad_time

            # 5. 按小时统计
            for order in period_orders:
                hour = order.create_time.hour
                if hour not in timing_analysis['hourly_distribution']:
                    timing_analysis['hourly_distribution'][hour] = 0
                timing_analysis['hourly_distribution'][hour] += 1

                # 按星期统计
                weekday = order.create_time.strftime('%A')
                if weekday not in timing_analysis['weekday_distribution']:
                    timing_analysis['weekday_distribution'][weekday] = 0
                timing_analysis['weekday_distribution'][weekday] += 1

                # 提交时间
                timing_analysis['submit_times'].append(order.create_time)

                # 执行时间
                _et = getattr(order, 'execute_time', None)
                if _et is not None:
                    if not isinstance(_et, datetime):
                        _bad_n += 1
                        continue
                    try:
                        waiting_time = (_et - order.create_time).total_seconds()
                    except TypeError:
                        _bad_n += 1
                        continue
                    # 负等待(iter221):执行早于创建是坏数据,标坏
                    # degraded 且不进等待统计,不得拉低均值冒快
                    if waiting_time < 0:
                        _bad_n += 1
                        continue
                    timing_analysis['execution_times'].append(_et)
                    timing_analysis['waiting_times'].append(waiting_time)

            # 6. 计算统计信息
            if timing_analysis['waiting_times']:
                timing_analysis['avg_waiting_time'] = statistics.mean(timing_analysis['waiting_times'])
                timing_analysis['max_waiting_time'] = max(timing_analysis['waiting_times'])
                timing_analysis['min_waiting_time'] = min(timing_analysis['waiting_times'])

            # 7. 找出最活跃的时间段
            if timing_analysis['hourly_distribution']:
                best_hour = max(timing_analysis['hourly_distribution'].items(), key=lambda x: x[1])
                timing_analysis['most_active_hour'] = {
                    'hour': best_hour[0],
                    'count': best_hour[1]
                }

            if timing_analysis['weekday_distribution']:
                best_weekday = max(timing_analysis['weekday_distribution'].items(), key=lambda x: x[1])
                timing_analysis['most_active_weekday'] = {
                    'weekday': best_weekday[0],
                    'count': best_weekday[1]
                }

            timing_analysis['eligible_count'] = _eligible
            timing_analysis['bad_count'] = _bad_n
            timing_analysis['duplicate_count'] = _dup_n
            timing_analysis['coverage'] = (
                (_eligible - _bad_n) / _eligible if _eligible else 0.0)
            timing_analysis['degraded'] = _bad_n > 0
            timing_analysis['assessed'] = timing_analysis['coverage'] > 0
            timing_analysis['sample_count'] = len(period_orders)
            logger.info(f"订单时间特征分析完成: {period.value}")
            return timing_analysis

        except Exception as e:
            logger.error(f"分析订单时间特征失败: {e}")
            return {'error': str(e), 'assessed': False}

    def analyze_order_risk(self, order_id: str) -> Dict[str, Any]:
        """
        分析订单风险

        Args:
            order_id: 订单ID

        Returns:
            Dict[str, Any]: 订单风险分析
        """
        try:
            logger.info(f"开始分析订单风险: {order_id}")

            # 1. 获取订单
            order = self.repository.get_order(order_id)
            if not order:
                logger.error(f"订单不存在: {order_id}")
                return {'error': 'order_not_found', 'assessed': False}

            # 2. 获取成交记录
            fills = self.repository.get_order_fills(order_id, order.asset_type, raise_on_error=True)
            _id_errs, fills = self._identity_errors(order_id, order, fills)
            if _id_errs:
                return {'error': 'order_identity_mismatch', 'assessed': False,
                        'degraded': True, 'order_id': order_id,
                        'identity_errors': _id_errs, 'risk_level': 'UNKNOWN',
                        'risk_score': None}

            # 3. 计算风险指标
            risk_analysis = {
                'order_id': order_id,
                'risk_level': 'UNKNOWN',
                'risk_score': None,
                'risk_factors': [],
                'market_risk': None,  # 无成交未评估,不计0判LOW
                'execution_risk': None,  # 未执行未评估
                'liquidity_risk': None,
                'concentration_risk': None  # 无组合占比数据未评估,不计0
            }

            # 4. 市场风险（基于滑点）
            import math as _m
            if fills and isinstance(order.order_price,(int,float)) and not isinstance(order.order_price,bool) and _m.isfinite(order.order_price) and order.order_price>0:
                _pairs = [(abs(f.fill_price-order.order_price)/order.order_price, f.fill_quantity)
                          for f in fills
                          if all(isinstance(v,(int,float)) and not isinstance(v,bool) and _m.isfinite(v) for v in (f.fill_price,f.fill_quantity))
                          and f.fill_price>0 and f.fill_quantity>0]
                avg_slippage = (sum(a*q for a,q in _pairs)/sum(q for a,q in _pairs)) if _pairs else None
                if avg_slippage is None:
                    fills = []
                if avg_slippage is not None:
                    risk_analysis['market_risk'] = min(avg_slippage * 5000, 100)  # 2%滑点=100锚点
                if avg_slippage is not None and avg_slippage > 0.01:
                    risk_analysis['risk_factors'].append('高滑点风险')

            # 5. 执行风险（基于等待时间）
            if order.execute_time and order.create_time:
                waiting_time = (order.execute_time - order.create_time).total_seconds()
                if waiting_time >= 0:
                    risk_analysis['execution_risk'] = min(waiting_time / 3, 100)  # 300秒=100锚点
                    if waiting_time > 30:
                        risk_analysis['risk_factors'].append('执行延迟风险')

            # 6. 流动性风险（基于订单大小）
            if isinstance(order.order_quantity, (int, float)) and not isinstance(order.order_quantity, bool) and order.order_quantity > 0 and order.order_quantity == order.order_quantity and abs(order.order_quantity) != float('inf'):
                risk_analysis['liquidity_risk'] = min(order.order_quantity / 1000, 100)  # 10万股=100锚点(无ADV数据,绝对量口径)
                if order.order_quantity > 10000:
                    risk_analysis['risk_factors'].append('大额订单流动性风险')

            # 7. 集中度风险（基于资产类型）
            if order.asset_type in [AssetType.FUTURES, AssetType.OPTION]:
                risk_analysis['concentration_risk'] = 30
                risk_analysis['risk_factors'].append('衍生品集中度风险')

            # 8. 综合评分只对已评估维度按权重归一,未评估不计0
            _dims = [('market_risk', 0.3), ('execution_risk', 0.3),
                     ('liquidity_risk', 0.25), ('concentration_risk', 0.15)]
            _assessed = [(k, w) for k, w in _dims
                         if isinstance(risk_analysis.get(k), (int, float))]
            risk_analysis['calibration']='slippage_2pct_wait_300s_qty_100k_anchors_no_adv'
            risk_analysis['assessed'] = len(_assessed) == len(_dims)
            risk_analysis['partial_assessed'] = bool(_assessed)
            risk_analysis['coverage'] = len(_assessed) / len(_dims)
            risk_analysis['unassessed'] = [k for k, _ in _dims
                                           if k not in dict(_assessed)]
            if _assessed:
                _wsum = sum(w for _, w in _assessed)
                risk_analysis['risk_score'] = sum(
                    risk_analysis[k] * w for k, w in _assessed) / _wsum
                if len(_assessed) < len(_dims):
                    risk_analysis['risk_level'] = 'UNKNOWN'  # 部分维度不给无条件等级
                elif risk_analysis['risk_score'] < 30:
                    risk_analysis['risk_level'] = 'LOW'
                elif risk_analysis['risk_score'] < 60:
                    risk_analysis['risk_level'] = 'MEDIUM'
                else:
                    risk_analysis['risk_level'] = 'HIGH'
            else:
                risk_analysis['risk_score'] = None
                risk_analysis['risk_level'] = 'UNKNOWN'

            logger.info(f"订单风险分析完成: {order_id} - 风险等级: {risk_analysis['risk_level']}")
            return risk_analysis

        except Exception as e:
            logger.error(f"分析订单风险失败: {e}")
            return {'error': str(e), 'assessed': False}

    def predict_order_fill_probability(self, order_request: Dict[str, Any]) -> Dict[str, Any]:
        """
        预测订单成交概率

        Args:
            order_request: 订单请求参数

        Returns:
            Dict[str, Any]: 预测结果
        """
        try:
            logger.info("开始预测订单成交概率")

            # 1. 获取历史订单数据
            _end = datetime.now(); _start = _end - timedelta(days=180)
            orders = self._query_orders_paged(_start, _end,
                                              stock_code=order_request.get('stock_code'),
                                              max_orders=50000)

            # 2. 筛选相似订单
            similar_orders = []
            for order in orders:
                if (order.stock_code == order_request.get('stock_code') and
                    order.order_type.value == order_request.get('order_type') and
                    order.asset_type.value == order_request.get('asset_type')):
                    similar_orders.append(order)

            if not similar_orders:
                return {
                    'probability': None,
                    'sample_size': 0,
                    'confidence': 'LOW',
                    'factors': {
                        'historical_data': '无历史数据',
                        'market_conditions': '未知'
                    }
                }

            # 3. 计算成交率:只用终态单分母,在途不算失败
            _terminal = [o for o in similar_orders if o.order_status in
                         (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
                          OrderStatus.FAILED,
                          getattr(OrderStatus,'PARTIALLY_CANCELLED',OrderStatus.CANCELLED),
                          getattr(OrderStatus,'EXPIRED',OrderStatus.CANCELLED))]
            if not _terminal:
                return {'probability': None, 'sample_size': 0,
                        'pending_count': len(similar_orders), 'confidence': 'LOW',
                        'factors': {'historical_data': '仅在途单未评估'}}
            def _w(o):
                if o.order_status==OrderStatus.FILLED: return 1.0
                _fr=getattr(o,'fill_ratio',None)
                return float(_fr) if isinstance(_fr,(int,float)) and not isinstance(_fr,bool) and 0<=_fr<=1 else 0.0
            fill_probability = sum(_w(o) for o in _terminal) / len(_terminal)
            import math as _mp
            _z=1.96; _n=len(_terminal); _den=1+_z*_z/_n
            _cen=(fill_probability+_z*_z/(2*_n))/_den
            _half=_z*_mp.sqrt(fill_probability*(1-fill_probability)/_n+_z*_z/(4*_n*_n))/_den
            _wilson=(max(0.0,_cen-_half),min(1.0,_cen+_half))
            _pending = len(similar_orders) - len(_terminal)

            # 4. 分析影响因子
            factors = {
                'historical_data': f'基于 {len(_terminal)} 个终态历史订单(在途{_pending}不计)',
                'fill_rate': f'历史成交率: {fill_probability:.2%}',
                'sample_size': '样本量充足' if len(similar_orders) > 100 else '样本量有限'
            }

            _width=_wilson[1]-_wilson[0]
            confidence = 'HIGH' if _width<=0.1 else 'MEDIUM' if _width<=0.25 else 'LOW'

            logger.info(f"订单成交概率预测完成: {fill_probability:.2%} (置信度: {confidence})")
            return {
                'probability': fill_probability,
                'historical_fill_rate': fill_probability,
                'calibrated': False,
                'wilson_interval': _wilson,
                'sample_size': len(_terminal),
                'pending_count': _pending,
                'confidence': confidence,
                'factors': factors
            }

        except Exception as e:
            logger.error(f"预测订单成交概率失败: {e}")
            return {
                'probability': None,
                'sample_size': 0,
                'confidence': None,
                'error': str(e),
                'factors': {'error': str(e)}
            }

    def export_report_to_csv(self, report: Dict[str, Any], file_path: str) -> bool:
        """导出报告到CSV文件;空/错误报告显式失败"""
        _err = _report_exportable(report)
        if _err:
            self.last_export_error = _err
            logger.error(f"空/未评估报告拒绝导出CSV: {_err}")
            return False
        _overall = report.get('overall_analysis')
        _assets = report.get('asset_type_analysis')
        if not (isinstance(_overall, dict) and _overall) \
                and not (isinstance(_assets, dict) and _assets):
            self.last_export_error = 'empty_report_sections'
            logger.error("报告无overall/asset分析段拒绝导出CSV假成功")
            return False
        try:
            import math as _m_csv
            def _finite_cells(_obj):
                if isinstance(_obj, dict):
                    return all(_finite_cells(_v) for _v in _obj.values())
                if isinstance(_obj, (list, tuple)):
                    return all(_finite_cells(_v) for _v in _obj)
                if isinstance(_obj, float):
                    return _m_csv.isfinite(_obj)
                return True
            if not _finite_cells(report):
                self.last_export_error = 'non_finite_report_values'
                return False
            import csv

            def _cell(v):
                _s = v if isinstance(v,str) else v
                if isinstance(_s,str) and _s[:1] in ('=','+','-','@','\t','\r'):
                    return "'" + _s
                return _s
            import io as _io
            _buf = _io.StringIO(newline='')
            if True:
                _raw_writer = csv.writer(_buf)
                class _SafeWriter:
                    def writerow(self, row):
                        return _raw_writer.writerow([_cell(v) for v in row])
                writer = _SafeWriter()

                # 写入整体分析
                writer.writerow(['整体分析'])
                writer.writerow(['指标', '值'])

                overall = report.get('overall_analysis', {})
                if 'execution_analysis' in overall:
                    for key, value in overall['execution_analysis'].items():
                        writer.writerow([key, value])

                writer.writerow([])

                # 写入资产类型分析
                writer.writerow(['资产类型分析'])
                asset_analysis = report.get('asset_type_analysis', {})
                for asset_type, analysis in asset_analysis.items():
                    writer.writerow([f'资产类型: {asset_type}'])
                    for key, value in analysis.items():
                        writer.writerow([key, value])
                    writer.writerow([])

                # 写入建议
                writer.writerow(['建议'])
                recommendations = report.get('recommendations', [])
                for i, rec in enumerate(recommendations, 1):
                    writer.writerow([i, rec])

            _atomic_write_text(file_path, _buf.getvalue())
            logger.info(f"报告已导出到: {file_path}")
            return True
        except Exception as e:
            logger.error(f"导出报告失败: {e}")
            return False
