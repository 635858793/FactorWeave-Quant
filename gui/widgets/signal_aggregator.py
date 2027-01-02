#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
智能信号聚合系统
结合技术分析、情绪分析等多种数据源，生成综合交易信号和提醒
"""

from PyQt5.QtCore import QObject, pyqtSignal
from core.cache_freshness import is_fresh_dt
from typing import Dict, List, Any, Optional, Tuple, Union
from dataclasses import dataclass
from enum import Enum
import pandas as pd
import numpy as np
from datetime import datetime
import json
import math
import copy

from loguru import logger

class SignalSourceType(Enum):
    """信号来源类型"""
    TECHNICAL = "technical"
    SENTIMENT = "sentiment"
    FUNDAMENTAL = "fundamental"
    MONEY_FLOW = "money_flow"
    NEWS = "news"
    VOLUME = "volume"

class SignalStrength(Enum):
    """信号强度"""
    VERY_WEAK = 1
    WEAK = 2
    MODERATE = 3
    STRONG = 4
    VERY_STRONG = 5

class AlertLevel(Enum):
    """提醒级别"""
    INFO = "info"          # 信息提示
    WARNING = "warning"    # 警告
    DANGER = "danger"      # 危险
    SUCCESS = "success"    # 成功信号

@dataclass
class TradingSignal:
    """交易信号数据类"""
    signal_id: str
    signal_type: SignalSourceType
    direction: str  # "buy", "sell", "hold"
    strength: SignalStrength
    score: float  # 规则先验评分 0-1，未校准非概率
    message: str
    details: Dict[str, Any]
    timestamp: datetime
    source_data: Dict[str, Any]
    confidence_source: str = 'rule_prior_unvalidated'
    confidence_calibrated: bool = False
    symbol: Optional[str] = None
    # iter220B: 源时间新鲜度显式标记,缺源时间不得冒充 fresh
    stale: bool = False
    degraded: bool = False
    stale_reason: Optional[str] = None
    data_timestamp_status: str = 'unknown'

    @property
    def confidence(self):
        """未校准先验不是概率置信度，恒 None 与全仓契约一致。"""
        return None

@dataclass
class AggregatedAlert:
    """聚合警报数据类"""
    alert_id: str
    level: AlertLevel
    title: str
    message: str
    signals: List[TradingSignal]
    overall_score: float  # 未校准规则评分，非概率
    recommended_action: str
    timestamp: datetime
    expires_at: Optional[datetime] = None
    stale: bool = False
    degraded: bool = False
    stale_reason: Optional[str] = None
    score_source: str = 'rule_prior_unvalidated'
    score_calibrated: bool = False

class TechnicalSignalDetector:
    """技术信号检测器"""

    def __init__(self):
        self.name = "技术信号检测器"
        self._prev_macd_state = None  # 兼容旧引用,不再作跨标的状态
        self._prev_macd_by_symbol = {}

    @staticmethod
    def _finite_range(value, lo=None, hi=None):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        v = float(value)
        if not math.isfinite(v):
            return None
        if lo is not None and v < lo:
            return None
        if hi is not None and v > hi:
            return None
        return v

    @staticmethod
    def _resolve_identity(values):
        """身份别名全量互核:占位空值忽略,其余任一无效/冲突→(None,True)。

        与 _filter_identity/identity_conflict 口径一致:600000 与
        600000.SH 视为同一标的不误杀,600000 与 000001 冲突拒绝。
        无任何身份值→(None,False)(与冲突区分,调用方据此决定是否产信号)。
        """
        vals = [v for v in values
                if v is not None and str(v).strip()
                and str(v).strip().lower() not in ('nan', 'none', 'null', '<na>')]
        if not vals:
            return None, False
        if any(isinstance(v, bool) or not (
                isinstance(v, (str, int))
                or (type(v).__module__.startswith('numpy')
                    and type(v).__name__ in ('int8', 'int16', 'int32', 'int64',
                                             'uint8', 'uint16', 'uint32', 'uint64')))
               for v in vals):
            return None, True
        from core.symbol_identity import identity_conflict
        if identity_conflict(vals):
            return None, True
        return str(vals[0]).strip(), False

    @classmethod
    def _extract_symbol_checked(cls, kdata, indicators):
        """indicators 顶层/macd 内别名与 kdata 身份列/attrs 全互核。"""
        values = []
        ind = indicators if isinstance(indicators, dict) else {}
        for src in (ind, ind.get('macd') if isinstance(ind.get('macd'), dict) else {}):
            for k in ('symbol', 'code', 'stock_code'):
                if k in src:
                    values.append(src.get(k))
        if kdata is not None and hasattr(kdata, 'columns'):
            for k in ('symbol', 'code', 'stock_code'):
                if k in kdata.columns:
                    try:
                        col = kdata[k]
                        # 重复列名时 col 为 DataFrame,逐列收集
                        series_list = ([col.iloc[:, i] for i in range(col.shape[1])]
                                       if hasattr(col, 'columns') else [col])
                        for series in series_list:
                            seen = []
                            for v in series.dropna().unique():
                                if v not in seen:
                                    seen.append(v)
                            values.extend(seen)
                    except Exception:
                        return None, True  # 身份列不可读不冒充无身份
            attrs = getattr(kdata, 'attrs', {}) or {}
            if isinstance(attrs, dict):
                for k in ('symbol', 'code', 'stock_code'):
                    if k in attrs:
                        values.append(attrs.get(k))
        return cls._resolve_identity(values)

    @classmethod
    def _extract_symbol(cls, kdata, indicators):
        symbol, _conflict = cls._extract_symbol_checked(kdata, indicators)
        return symbol

    @staticmethod
    def _data_timestamp(kdata):
        """信号时间用数据时间,不用now冒充新鲜;无数据时间才用now并标注。

        iter220B: 多时间列末行全量互核,冲突返回 conflict 不首胜。
        """
        try:
            if kdata is not None and len(kdata):
                _found = []
                for col in ('datetime', 'date', 'time', 'timestamp',
                            'trade_date'):
                    if col in kdata.columns:
                        _v = kdata[col].iloc[-1]
                        if _v is None or (isinstance(_v, float)
                                          and _v != _v) \
                                or (isinstance(_v, str) and not _v.strip()):
                            continue
                        ts = pd.to_datetime(_v, errors='coerce')
                        if pd.isna(ts):
                            return None, 'conflict'
                        _found.append((ts.to_pydatetime().replace(tzinfo=None),
                                       col in ('date', 'trade_date')))
                if _found:
                    for i in range(len(_found)):
                        for j in range(i + 1, len(_found)):
                            (_a, _ao), (_b, _bo) = _found[i], _found[j]
                            if _ao or _bo:
                                if _a.date() != _b.date():
                                    return None, 'conflict'
                            elif abs((_a - _b).total_seconds()) > 1:
                                return None, 'conflict'
                    return next((d for d, o in _found if not o),
                                _found[0][0]), 'data'
                idx = kdata.index[-1]
                ts = pd.to_datetime(idx, errors='coerce')
                if pd.notna(ts) and not isinstance(idx, (int, float)):
                    return ts.to_pydatetime().replace(tzinfo=None), 'data'
        except Exception:
            pass
        return datetime.now(), 'now_no_data_time'

    def detect_signals(self, kdata: pd.DataFrame, technical_indicators: Dict[str, Any]) -> List[TradingSignal]:
        """检测技术信号;量域校验+标的分键+数据时间。"""
        signals = []
        try:
            if kdata is None or (hasattr(kdata, 'empty') and kdata.empty):
                return signals
            indicators = technical_indicators if isinstance(technical_indicators, dict) else {}
            symbol, _id_conflict = self._extract_symbol_checked(kdata, indicators)
            if _id_conflict:
                logger.warning("技术信号身份别名/kdata身份冲突,拒绝不产信号防串号")
                return []
            current_time, time_source = self._data_timestamp(kdata)
            if time_source == 'conflict' or current_time is None:
                logger.warning("技术信号多时间列冲突/非法,拒绝不产信号")
                return []
            if time_source == 'data' and (current_time - datetime.now()).total_seconds() > 86400:
                logger.warning(f"技术信号数据时间未来,拒绝: {current_time}")
                return []
            if 'rsi' in indicators:
                rsi_value = self._finite_range(indicators['rsi'], 0, 100)
                if rsi_value is None:
                    logger.warning(f"RSI量域非法跳过: {indicators['rsi']!r}")
                else:
                    sig = self._detect_rsi_signal(rsi_value, current_time)
                    if sig: signals.append(sig)
            if 'macd' in indicators:
                if symbol is None:
                    logger.warning("MACD无标的身份,金叉状态无法分键,跳过不串号")
                elif isinstance(indicators['macd'], dict):
                    sig = self._detect_macd_signal(indicators['macd'], current_time, symbol=symbol)
                    if sig: signals.append(sig)
            if 'ma' in indicators and isinstance(indicators['ma'], dict):
                sig = self._detect_ma_signal(kdata, indicators['ma'], current_time)
                if sig: signals.append(sig)
            sig = self._detect_price_breakthrough(kdata, current_time)
            if sig: signals.append(sig)
            # iter220B: 无数据时间标 stale_unknown,不盖 now 冒充新鲜
            if time_source != 'data':
                _ts_status = 'stale_unknown'
            elif (datetime.now() - current_time).total_seconds() <= 3600:
                _ts_status = 'fresh'
            else:
                _ts_status = 'stale'
            for sig in signals:
                sig.symbol = symbol
                sig.data_timestamp_status = _ts_status
                sig.stale = _ts_status != 'fresh'
                sig.degraded = _ts_status != 'fresh'
                sig.stale_reason = None if _ts_status == 'fresh' \
                    else _ts_status
                sig.details = {**sig.details, 'symbol': symbol,
                               'data_timestamp': (current_time.isoformat()
                                                  if time_source == 'data'
                                                  else None),
                               'data_timestamp_status': _ts_status,
                               'stale': sig.stale,
                               'degraded': sig.degraded,
                               'time_source': time_source}
        except Exception as e:
            logger.info(f"技术信号检测错误: {e}")
        return signals

    def _detect_rsi_signal(self, rsi_value: float, timestamp: datetime) -> Optional[TradingSignal]:
        """检测RSI信号"""
        if rsi_value >= 80:
            return TradingSignal(
                signal_id=f"rsi_overbought_{timestamp.timestamp()}",
                signal_type=SignalSourceType.TECHNICAL,
                direction="sell",
                strength=SignalStrength.STRONG if rsi_value >= 85 else SignalStrength.MODERATE,
                score=min(0.95, (rsi_value - 70) / 30),
                message=f"RSI严重超买 ({rsi_value:.1f})",
                details={"rsi_value": rsi_value, "threshold": 80},
                timestamp=timestamp,
                source_data={"indicator": "RSI", "value": rsi_value}
            )
        elif rsi_value <= 20:
            return TradingSignal(
                signal_id=f"rsi_oversold_{timestamp.timestamp()}",
                signal_type=SignalSourceType.TECHNICAL,
                direction="buy",
                strength=SignalStrength.STRONG if rsi_value <= 15 else SignalStrength.MODERATE,
                score=min(0.95, (30 - rsi_value) / 30),
                message=f"RSI严重超卖 ({rsi_value:.1f})",
                details={"rsi_value": rsi_value, "threshold": 20},
                timestamp=timestamp,
                source_data={"indicator": "RSI", "value": rsi_value}
            )
        return None

    def _detect_macd_signal(self, macd_data: Dict[str, Any], timestamp: datetime, symbol: str = None) -> Optional[TradingSignal]:
        """检测MACD信号 - 仅金叉/死叉时刻触发"""
        try:
            if 'dif' in macd_data and 'dea' in macd_data:
                dif = self._finite_range(macd_data['dif'])
                dea = self._finite_range(macd_data['dea'])
                if dif is None or dea is None or not symbol:
                    return None
                curr_state = dif > dea
                _prev = self._prev_macd_by_symbol.get(symbol)
                if _prev is not None and abs(dif - dea) > 0.01:
                    if curr_state and not _prev:
                        self._prev_macd_by_symbol[symbol] = curr_state
                        return TradingSignal(
                            signal_id=f"macd_golden_cross_{timestamp.timestamp()}",
                            signal_type=SignalSourceType.TECHNICAL,
                            direction="buy",
                            strength=SignalStrength.MODERATE,
                            score=0.7,
                            message="MACD金叉信号",
                            details={"dif": dif, "dea": dea},
                            timestamp=timestamp,
                            source_data=copy.deepcopy(macd_data)
                        )
                    elif not curr_state and _prev:
                        self._prev_macd_by_symbol[symbol] = curr_state
                        return TradingSignal(
                            signal_id=f"macd_death_cross_{timestamp.timestamp()}",
                            signal_type=SignalSourceType.TECHNICAL,
                            direction="sell",
                            strength=SignalStrength.MODERATE,
                            score=0.7,
                            message="MACD死叉信号",
                            details={"dif": dif, "dea": dea},
                            timestamp=timestamp,
                            source_data=copy.deepcopy(macd_data)
                        )

                self._prev_macd_by_symbol[symbol] = curr_state
        except Exception as e:
            logger.info(f"MACD信号检测错误: {e}")

        return None

    def _detect_ma_signal(self, kdata: pd.DataFrame, ma_data: Dict[str, Any], timestamp: datetime) -> Optional[TradingSignal]:
        """检测均线信号"""
        try:
            if len(kdata) < 2:
                return None

            current_price = self._finite_range(kdata.iloc[-1]['close'], 0)
            if current_price is None or current_price <= 0:
                return None
            if 'ma5' in ma_data and 'ma20' in ma_data:
                ma5 = self._finite_range(ma_data['ma5'], 0)
                ma20 = self._finite_range(ma_data['ma20'], 0)
                if not ma5 or not ma20:
                    return None

                # 价格突破均线
                if current_price > ma5 > ma20:
                    return TradingSignal(
                        signal_id=f"ma_breakthrough_{timestamp.timestamp()}",
                        signal_type=SignalSourceType.TECHNICAL,
                        direction="buy",
                        strength=SignalStrength.MODERATE,
                        score=0.65,
                        message="价格突破短期均线",
                        details={"price": current_price, "ma5": ma5, "ma20": ma20},
                        timestamp=timestamp,
                        source_data=copy.deepcopy(ma_data)
                    )
                elif current_price < ma5 < ma20:
                    return TradingSignal(
                        signal_id=f"ma_breakdown_{timestamp.timestamp()}",
                        signal_type=SignalSourceType.TECHNICAL,
                        direction="sell",
                        strength=SignalStrength.MODERATE,
                        score=0.65,
                        message="价格跌破短期均线",
                        details={"price": current_price, "ma5": ma5, "ma20": ma20},
                        timestamp=timestamp,
                        source_data=copy.deepcopy(ma_data)
                    )
        except Exception as e:
            logger.info(f"均线信号检测错误: {e}")

        return None

    def _detect_price_breakthrough(self, kdata: pd.DataFrame, timestamp: datetime) -> Optional[TradingSignal]:
        """检测价格突破信号"""
        try:
            if len(kdata) < 20:
                return None

            recent_data = kdata.tail(20)
            current_price = self._finite_range(recent_data.iloc[-1]['close'], 0)
            prior = recent_data.iloc[:-1]
            recent_high = self._finite_range(prior['high'].max(), 0)
            recent_low = self._finite_range(prior['low'].min(), 0)
            if not current_price or not recent_high or not recent_low or recent_high < recent_low:
                return None

            # 突破近期高点
            if current_price >= recent_high * 1.02:  # 2%的突破确认
                return TradingSignal(
                    signal_id=f"price_breakthrough_high_{timestamp.timestamp()}",
                    signal_type=SignalSourceType.TECHNICAL,
                    direction="buy",
                    strength=SignalStrength.STRONG,
                    score=0.8,
                    message=f"突破近期高点 ({recent_high:.2f})",
                    details={"current_price": current_price, "recent_high": recent_high},
                    timestamp=timestamp,
                    source_data={"breakthrough_type": "high"}
                )
            # 跌破近期低点
            elif current_price <= recent_low * 0.98:  # 2%的跌破确认
                return TradingSignal(
                    signal_id=f"price_breakdown_low_{timestamp.timestamp()}",
                    signal_type=SignalSourceType.TECHNICAL,
                    direction="sell",
                    strength=SignalStrength.STRONG,
                    score=0.8,
                    message=f"跌破近期低点 ({recent_low:.2f})",
                    details={"current_price": current_price, "recent_low": recent_low},
                    timestamp=timestamp,
                    source_data={"breakdown_type": "low"}
                )
        except Exception as e:
            logger.info(f"价格突破信号检测错误: {e}")

        return None

class SentimentSignalDetector:
    """情绪信号检测器"""

    def __init__(self):
        self.name = "情绪信号检测器"

    @staticmethod
    def _resolve_source_time(data):
        """iter220B: 多时间别名全量互核,返回 (datetime|None, status)。

        status: fresh/stale/stale_unknown(缺源时间)/conflict/invalid/future。
        等价时刻(同日 date-only 与 datetime)放行,真冲突不首胜。
        """
        import re as _re
        parsed = []  # (datetime, date_only)
        for key in ('timestamp', 'datetime', 'date', 'trade_date'):
            if key not in data:
                continue
            value = data[key]
            if value is None or (isinstance(value, float)
                                 and value != value) \
                    or (isinstance(value, str) and not value.strip()):
                continue
            if isinstance(value, bool):
                return None, 'invalid'
            date_only = False
            try:
                if isinstance(value, (int, float)):
                    _v = float(value)
                    if not math.isfinite(_v) or _v <= 0:
                        return None, 'invalid'
                    # epoch 秒/毫秒,拒绝 pd.to_datetime 数值纳秒误读
                    _sec = _v / 1000.0 if _v > 1e12 else _v
                    if not (1e8 < _sec < 4e10):
                        return None, 'invalid'
                    _dt = datetime.fromtimestamp(_sec)
                else:
                    if isinstance(value, str) and _re.fullmatch(
                            r'\d{4}[-/]\d{1,2}[-/]\d{1,2}', value.strip()):
                        date_only = True
                    elif type(value).__name__ == 'date' \
                            and not isinstance(value, datetime):
                        date_only = True
                    _p = pd.to_datetime(value, errors='raise')
                    if _p is None or pd.isna(_p):
                        return None, 'invalid'
                    _dt = _p.to_pydatetime()
                    if _dt.tzinfo is not None:
                        from datetime import timezone as _tz
                        _dt = _dt.astimezone(_tz.utc).replace(tzinfo=None)
                        # 与本地 now 比较口径:转本地
                        _dt = _p.to_pydatetime().astimezone().replace(tzinfo=None)
            except Exception:
                return None, 'invalid'
            parsed.append((_dt, date_only))
        if not parsed:
            return None, 'stale_unknown'
        for i in range(len(parsed)):
            for j in range(i + 1, len(parsed)):
                (_a, _ao), (_b, _bo) = parsed[i], parsed[j]
                if _ao or _bo:
                    if _a.date() != _b.date():
                        return None, 'conflict'
                elif abs((_a - _b).total_seconds()) > 1:
                    return None, 'conflict'
        # 取带时刻的最精确值
        _dt = next((d for d, o in parsed if not o), parsed[0][0])
        _age = (datetime.now() - _dt).total_seconds()
        if _age < -86400:
            return None, 'future'
        return _dt, ('fresh' if _age <= 3600 else 'stale')

    def detect_signals(self, sentiment_data: Dict[str, Any]) -> List[TradingSignal]:
        """检测情绪信号;量域:恐贪0-100,新闻情绪0-1,资金流-1..1,越界跳过不放大。

        iter220B: 缺源时间标 stale_unknown/degraded 不产 fresh;
        多时间别名冲突/非法/远未来拒绝不产信号。
        """
        signals = []
        data = sentiment_data if isinstance(sentiment_data, dict) else {}
        _src_time, _ts_status = self._resolve_source_time(data)
        if _ts_status in ('conflict', 'invalid', 'future'):
            logger.warning(f"情绪数据时间{_ts_status},拒绝不产信号")
            return []
        # 缺源时间:信号时间仅为检测时刻,显式标 stale_unknown 不冒充源时间
        current_time = _src_time if _src_time is not None else datetime.now()
        symbol, _id_conflict = TechnicalSignalDetector._resolve_identity(
            [data.get(k) for k in ('symbol', 'code', 'stock_code') if k in data])
        if _id_conflict:
            logger.warning("情绪信号身份别名冲突,拒绝不产信号防串号")
            return []
        def _range(v, lo, hi):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                return None
            v = float(v)
            return v if lo <= v <= hi else None
        try:
            if 'fear_greed_index' in data:
                v = _range(data['fear_greed_index'], 0, 100)
                if v is None: logger.warning(f"恐贪量域非法跳过: {data['fear_greed_index']!r}")
                else:
                    sig = self._detect_fear_greed_signal(v, current_time)
                    if sig: signals.append(sig)
            if 'news_sentiment' in data:
                v = _range(data['news_sentiment'], 0, 1)
                if v is None: logger.warning(f"新闻情绪量域非法(须0-1)跳过: {data['news_sentiment']!r}")
                else:
                    sig = self._detect_news_sentiment_signal(v, current_time)
                    if sig: signals.append(sig)
            if 'money_flow' in data:
                v = _range(data['money_flow'], -1, 1)
                if v is None: logger.warning(f"资金流量域非法(须-1..1)跳过: {data['money_flow']!r}")
                else:
                    sig = self._detect_money_flow_signal(v, current_time)
                    if sig: signals.append(sig)
            for sig in signals:
                sig.symbol = symbol
                sig.data_timestamp_status = _ts_status
                sig.stale = _ts_status != 'fresh'
                sig.degraded = _ts_status != 'fresh'
                sig.stale_reason = None if _ts_status == 'fresh' \
                    else _ts_status
                sig.details = {**sig.details, 'symbol': symbol,
                               'data_timestamp': (_src_time.isoformat()
                                                  if _src_time else None),
                               'data_timestamp_status': _ts_status,
                               'stale': sig.stale,
                               'degraded': sig.degraded}
        except Exception as e:
            logger.info(f"情绪信号检测错误: {e}")
        return signals

    def _detect_fear_greed_signal(self, fear_greed_index: float, timestamp: datetime) -> Optional[TradingSignal]:
        """检测恐贪指数信号"""
        if fear_greed_index >= 85:
            return TradingSignal(
                signal_id=f"fear_greed_extreme_greed_{timestamp.timestamp()}",
                signal_type=SignalSourceType.SENTIMENT,
                direction="sell",
                strength=SignalStrength.VERY_STRONG,
                score=0.9,
                message=f"极度贪婪警告 ({fear_greed_index:.0f}/100)",
                details={"fear_greed_index": fear_greed_index},
                timestamp=timestamp,
                source_data={"indicator": "fear_greed_index", "value": fear_greed_index}
            )
        elif fear_greed_index <= 15:
            return TradingSignal(
                signal_id=f"fear_greed_extreme_fear_{timestamp.timestamp()}",
                signal_type=SignalSourceType.SENTIMENT,
                direction="buy",
                strength=SignalStrength.VERY_STRONG,
                score=0.9,
                message=f"极度恐惧机会 ({fear_greed_index:.0f}/100)",
                details={"fear_greed_index": fear_greed_index},
                timestamp=timestamp,
                source_data={"indicator": "fear_greed_index", "value": fear_greed_index}
            )
        return None

    def _detect_news_sentiment_signal(self, news_sentiment: float, timestamp: datetime) -> Optional[TradingSignal]:
        """检测新闻情绪信号"""
        # 转换为0-100范围
        sentiment_score = news_sentiment * 100

        if sentiment_score >= 80:
            return TradingSignal(
                signal_id=f"news_very_positive_{timestamp.timestamp()}",
                signal_type=SignalSourceType.NEWS,
                direction="buy",
                strength=SignalStrength.MODERATE,
                score=0.6,
                message=f"新闻情绪极度乐观 ({sentiment_score:.0f}/100)",
                details={"news_sentiment": sentiment_score},
                timestamp=timestamp,
                source_data={"indicator": "news_sentiment", "value": news_sentiment}
            )
        elif sentiment_score <= 20:
            return TradingSignal(
                signal_id=f"news_very_negative_{timestamp.timestamp()}",
                signal_type=SignalSourceType.NEWS,
                direction="sell",
                strength=SignalStrength.MODERATE,
                score=0.6,
                message=f"新闻情绪极度悲观 ({sentiment_score:.0f}/100)",
                details={"news_sentiment": sentiment_score},
                timestamp=timestamp,
                source_data={"indicator": "news_sentiment", "value": news_sentiment}
            )
        return None

    def _detect_money_flow_signal(self, money_flow: float, timestamp: datetime) -> Optional[TradingSignal]:
        """检测资金流向信号"""
        if money_flow >= 0.8:
            return TradingSignal(
                signal_id=f"money_flow_strong_inflow_{timestamp.timestamp()}",
                signal_type=SignalSourceType.MONEY_FLOW,
                direction="buy",
                strength=SignalStrength.STRONG,
                score=0.75,
                message=f"大量资金流入 ({money_flow:.2f})",
                details={"money_flow": money_flow},
                timestamp=timestamp,
                source_data={"indicator": "money_flow", "value": money_flow}
            )
        elif money_flow <= -0.8:
            return TradingSignal(
                signal_id=f"money_flow_strong_outflow_{timestamp.timestamp()}",
                signal_type=SignalSourceType.MONEY_FLOW,
                direction="sell",
                strength=SignalStrength.STRONG,
                score=0.75,
                message=f"大量资金流出 ({money_flow:.2f})",
                details={"money_flow": money_flow},
                timestamp=timestamp,
                source_data={"indicator": "money_flow", "value": money_flow}
            )
        return None

class SignalAggregator(QObject):
    """
    信号聚合器 - 核心组件

    负责多源信号(TECHNICAL/SENTIMENT/FUNDAMENTAL/MONEY_FLOW)的聚合、加权评分与警报生成。

    优先级规则:
    - 信号优先级: 时间维度(最新信号) > 信号强度(SignalStrength) > 信号源可信度
    - 评分权重: 技术类(0.4) > 情绪类(0.3) > 基本面(0.2) > 资金流向(0.1)
    - 冲突处理: 同一方向至少2个信号才触发聚合警报，看涨/看跌分别独立聚合
    - 综合评分: Σ(置信度 × 权重 × 强度系数) / Σ(权重)，强度系数 = SignalStrength.value / 5.0
    - 警报级别: score >= 0.8 → SUCCESS/DANGER, >= 0.6 → WARNING, < 0.6 → INFO
    - 特殊组合: 技术超买 + 情绪贪婪 → DANGER(0.9), 技术突破 + 情绪恐惧 → WARNING(0.7)
    """

    # 信号
    alert_generated = pyqtSignal(AggregatedAlert)  # 生成聚合警报
    signal_detected = pyqtSignal(TradingSignal)    # 检测到单个信号

    def __init__(self):
        super().__init__()
        self.technical_detector = TechnicalSignalDetector()
        self.sentiment_detector = SentimentSignalDetector()

        # 信号权重配置
        self.signal_weights = {
            SignalSourceType.TECHNICAL: 0.4,
            SignalSourceType.SENTIMENT: 0.3,
            SignalSourceType.FUNDAMENTAL: 0.2,
            SignalSourceType.MONEY_FLOW: 0.1
        }

        # 信号历史记录
        self.last_fundamental_status = 'not_provided'
        self.last_degraded_sources = []
        self.signal_history: List[TradingSignal] = []
        self.alert_history: List[AggregatedAlert] = []

    # 陈旧门:信号时间窗(组合内最大跨度)与新鲜度上限;超限标 stale/degraded,
    # alert 时间戳取信号 max ts,永不盖 now 冒充当前。
    SIGNAL_WINDOW_SECONDS = 3600
    STALE_AFTER_SECONDS = 3600

    @classmethod
    def _staleness(cls, signals):
        from datetime import timezone as _tz
        def _naive(_t):
            return _t.astimezone(_tz.utc).replace(tzinfo=None) if _t.tzinfo else _t
        _pairs = [(x.timestamp, _naive(x.timestamp)) for x in signals]
        _max = max(_pairs, key=lambda _p: _p[1])[0]
        _max_n = max(_p[1] for _p in _pairs)
        _min_n = min(_p[1] for _p in _pairs)
        _now = datetime.now(tz=_tz.utc).replace(tzinfo=None) \
            if _max.tzinfo else datetime.now()
        _age = (_now - _max_n).total_seconds()
        _span = (_max_n - _min_n).total_seconds()
        _reasons = []
        # iter220B: 任一信号源时间未知/陈旧,聚合不得产 fresh
        for _s in signals:
            _st = getattr(_s, 'data_timestamp_status', None) or \
                (_s.details.get('data_timestamp_status')
                 if isinstance(getattr(_s, 'details', None), dict) else None)
            if getattr(_s, 'stale', False) or _st in ('stale_unknown', 'stale'):
                _reasons.append(_st or getattr(_s, 'stale_reason', None)
                                or 'stale_signal')
        if _age > cls.STALE_AFTER_SECONDS:
            _reasons.append(f'signal_age_{int(_age)}s')
        if _age < -300:
            _reasons.append('signal_from_future')
        if _span > cls.SIGNAL_WINDOW_SECONDS:
            _reasons.append(f'signal_span_{int(_span)}s')
        _reasons = list(dict.fromkeys(_reasons))
        return _max, bool(_reasons), ';'.join(_reasons) or None

    def _deduplicate_signals(self, signals: List[TradingSignal]) -> List[TradingSignal]:
        """按(标的,类型,方向)去重:反向/跨标的不吞;不改活对象。"""
        from datetime import timedelta
        if not signals:
            return signals
        groups = {}
        for signal in signals:
            key = (getattr(signal, 'symbol', None), signal.signal_type, signal.direction)
            groups.setdefault(key, []).append(signal)
        deduplicated = []
        time_window = timedelta(minutes=5)
        for group_signals in groups.values():
            ordered = sorted(group_signals, key=lambda x: x.timestamp)
            current = [ordered[0]]
            for sig in ordered[1:]:
                if sig.timestamp - current[0].timestamp <= time_window:
                    current.append(sig)
                else:
                    deduplicated.append(self._merge_group(current))
                    current = [sig]
            deduplicated.append(self._merge_group(current))
        return sorted(deduplicated, key=lambda x: x.timestamp)

    @staticmethod
    def _merge_group(group):
        latest = copy.deepcopy(group[-1])
        if len(group) > 1:
            latest.message = "; ".join(x.message for x in group)
            latest.details = {**latest.details, 'merged_count': len(group)}
        return latest

    def process_data(self,
                     kdata: pd.DataFrame,
                     technical_indicators: Dict[str, Any],
                     sentiment_data: Dict[str, Any],
                     fundamental_data: Optional[Dict[str, Any]] = None) -> List[AggregatedAlert]:
        """处理多源数据并生成聚合警报"""

        all_signals = []

        # 检测技术信号 - 趋势类/反转类信号
        technical_signals = self.technical_detector.detect_signals(kdata, technical_indicators)
        all_signals.extend(technical_signals)

        # 基本面未接入明示,不假装参与加权
        if fundamental_data:
            self.last_fundamental_status = 'not_connected'
            self.last_degraded_sources = ['fundamental_not_connected']
            logger.warning("基本面数据已提供但信号聚合未接入基本面检测器,未参与评分(degraded)")
        else:
            self.last_fundamental_status = 'not_provided'
            self.last_degraded_sources = []
        _sent = dict(sentiment_data) if isinstance(sentiment_data, dict) else {}
        if not any(_sent.get(k) for k in ('symbol', 'code', 'stock_code')):
            _sym = TechnicalSignalDetector._extract_symbol(
                kdata, technical_indicators if isinstance(technical_indicators, dict) else {})
            if _sym:
                _sent['symbol'] = _sym
        sentiment_signals = self.sentiment_detector.detect_signals(_sent)
        all_signals.extend(sentiment_signals)
        # 分数域校验:非法信号不进聚合
        all_signals = [x for x in all_signals
                       if isinstance(x.score, (int, float)) and not isinstance(x.score, bool)
                       and math.isfinite(float(x.score)) and 0 <= float(x.score) <= 1
                       and x.direction in ('buy', 'sell', 'hold')]

        all_signals = self._deduplicate_signals(all_signals)

        # 发射单个信号
        for signal in all_signals:
            self.signal_detected.emit(signal)

        # 存储信号历史（未去重的原始信号）
        self.signal_history.extend(all_signals)
        del self.signal_history[:-1000]

        # 生成聚合警报 - 按方向分组，每方向至少2个信号触发
        alerts = self._generate_aggregated_alerts(all_signals)

        # 发射聚合警报
        for alert in alerts:
            self.alert_generated.emit(alert)
            self.alert_history.append(alert)
            del self.alert_history[:-1000]

        return alerts

    def _generate_aggregated_alerts(self, signals: List[TradingSignal]) -> List[AggregatedAlert]:
        """
        生成聚合警报

        聚合规则:
        1. 按方向分组(buy/sell)，每组独立聚合，不混合
        2. 同一方向至少2个信号才触发聚合警报（避免单一误报）
        3. 冲突处理: 看涨/看跌信号同时存在时，分别独立生成各自方向的警报
        4. 特殊组合检测: 跨信号类型的组合信号（如技术超买+情绪贪婪）具有更高权重
        """
        alerts = []

        if not signals:
            return alerts

        # 按(标的,方向)分组:跨标的不拼凑同向信号
        _groups = {}
        for _s in signals:
            if _s.direction in ("buy", "sell"):
                _groups.setdefault((getattr(_s, 'symbol', None), _s.direction), []).append(_s)
        for (_sym, _dir), _grp in _groups.items():
            if len(_grp) >= 2:
                _ts = max(x.timestamp for x in _grp)
                alert = self._create_multi_signal_alert(_grp, _dir, _ts)
                if alert:
                    alerts.append(alert)

        # 检测特殊组合信号 - 跨类型的信号叠加具有更高的预测价值
        special_alerts = self._detect_special_combinations(signals)
        alerts.extend(special_alerts)

        return alerts

    def _create_multi_signal_alert(self, signals: List[TradingSignal], direction: str, timestamp: datetime) -> Optional[AggregatedAlert]:
        """
        创建多信号聚合警报

        加权评分公式:
        综合评分 = Σ(信号评分 × 信号源权重 × 强度系数) / Σ(信号源权重)
        - 信号源权重: TECHNICAL(0.4) > SENTIMENT(0.3) > FUNDAMENTAL(0.2) > MONEY_FLOW(0.1)
        - 强度系数: SignalStrength.value / 5.0，将1-5的强度映射到0.2-1.0
        """
        if not signals:
            return None

        # 计算综合评分 - 加权平均，考虑信号源类型权重和信号强度
        weighted_score = 0
        total_weight = 0

        for signal in signals:
            # 获取信号源权重: 技术类(0.4) > 情绪类(0.3) > 基本面(0.2) > 资金流向(0.1)
            weight = self.signal_weights.get(signal.signal_type, 0.1)
            # 强度系数: 将SignalStrength(1-5)映射到0.2-1.0范围
            strength_multiplier = signal.strength.value / 5.0
            weighted_score += signal.score * weight * strength_multiplier
            total_weight += weight

        if total_weight > 0:
            overall_score = weighted_score / total_weight
        else:
            overall_score = 0.0  # 无信号不编造

        # 根据综合评分划分警报级别
        # score >= 0.8: 高置信度 → SUCCESS(buy) / DANGER(sell)
        # score >= 0.6: 中等置信度 → WARNING
        # score < 0.6: 低置信度 → INFO
        if overall_score >= 0.8:
            level = AlertLevel.SUCCESS if direction == "buy" else AlertLevel.DANGER
        elif overall_score >= 0.6:
            level = AlertLevel.WARNING
        else:
            level = AlertLevel.INFO

        timestamp, _stale, _stale_reason = self._staleness(signals)
        # 生成消息
        signal_types = list(set(s.signal_type.value for s in signals))
        title = f"{'买入' if direction == 'buy' else '卖出'}信号聚合"
        message = f"检测到 {len(signals)} 个{direction}信号 ({', '.join(signal_types)})"

        return AggregatedAlert(
            alert_id=f"multi_signal_{direction}_{timestamp.timestamp()}",
            level=level,
            title=title,
            message=message,
            signals=signals,
            overall_score=overall_score,
            recommended_action=f"建议{direction}",
            timestamp=timestamp,
            stale=_stale, degraded=_stale, stale_reason=_stale_reason
        )

    def _detect_special_combinations(self, signals: List[TradingSignal], timestamp: datetime = None) -> List[AggregatedAlert]:
        # timestamp 入参已废弃:alert ts 取组合信号 max ts,不盖 now
        """
        检测特殊信号组合

        跨类型信号的叠加具有更高的预测价值。
        冲突处理规则: 当同类方向信号与异类情绪信号叠加时，以特殊组合为准，因为它综合了技术面和情绪面。
        """
        alerts = []

        # 检测"技术超买 + 情绪贪婪"组合 - 双重看空确认，评分均值
        _ob_syms = {getattr(s, 'symbol', None) for s in signals
                    if s.signal_type == SignalSourceType.TECHNICAL and s.direction == "sell" and "超买" in s.message}
        _gr_syms = {getattr(s, 'symbol', None) for s in signals
                    if s.signal_type == SignalSourceType.SENTIMENT and s.direction == "sell" and "贪婪" in s.message}
        technical_overbought = bool(_ob_syms & _gr_syms)
        sentiment_greed = technical_overbought
        _combo_sym = next(iter(_ob_syms & _gr_syms), None) if technical_overbought else None

        if technical_overbought and sentiment_greed:
            relevant_signals = [s for s in signals if getattr(s, 'symbol', None) == _combo_sym and
                                ((s.signal_type == SignalSourceType.TECHNICAL and "超买" in s.message) or
                                 (s.signal_type == SignalSourceType.SENTIMENT and "贪婪" in s.message))]

            _ts, _stale, _reason = self._staleness(relevant_signals)
            alert = AggregatedAlert(
                alert_id=f"overbought_greed_combo_{_ts.timestamp()}",
                level=AlertLevel.DANGER,
                title=" 强烈卖出信号",
                message="技术面超买 + 市场极度贪婪，建议谨慎或减仓",
                signals=relevant_signals,
                overall_score=sum(s.score for s in relevant_signals) / len(relevant_signals),
                recommended_action="强烈建议卖出或减仓（未校准规则评分）",
                timestamp=_ts, stale=_stale, degraded=_stale,
                stale_reason=_reason
            )
            alerts.append(alert)

        # 检测"技术突破 + 情绪恐惧"组合（逆向思维机会）- 技术面向好但市场恐惧，评分均值
        _bt_syms = {getattr(s, 'symbol', None) for s in signals
                    if s.signal_type == SignalSourceType.TECHNICAL and s.direction == "buy" and "突破" in s.message}
        _fe_syms = {getattr(s, 'symbol', None) for s in signals
                    if s.signal_type == SignalSourceType.SENTIMENT and "恐惧" in s.message}
        technical_breakthrough = bool(_bt_syms & _fe_syms)
        sentiment_fear = technical_breakthrough
        _combo_sym2 = next(iter(_bt_syms & _fe_syms), None) if technical_breakthrough else None

        if technical_breakthrough and sentiment_fear:
            relevant_signals = [s for s in signals if getattr(s, 'symbol', None) == _combo_sym2 and
                                ((s.signal_type == SignalSourceType.TECHNICAL and "突破" in s.message) or
                                 (s.signal_type == SignalSourceType.SENTIMENT and "恐惧" in s.message))]

            _ts, _stale, _reason = self._staleness(relevant_signals)
            alert = AggregatedAlert(
                alert_id=f"breakthrough_fear_combo_{_ts.timestamp()}",
                level=AlertLevel.WARNING,
                title=" 谨慎乐观信号",
                message="技术面突破 + 市场恐惧，可能存在逆向投资机会",
                signals=relevant_signals,
                overall_score=sum(s.score for s in relevant_signals) / len(relevant_signals),
                recommended_action="谨慎买入，密切关注（未校准规则评分）",
                timestamp=_ts, stale=_stale, degraded=_stale,
                stale_reason=_reason
            )
            alerts.append(alert)

        return alerts

    def get_signal_statistics(self) -> Dict[str, Any]:
        """获取信号统计信息"""
        recent_signals = [s for s in self.signal_history if
                          is_fresh_dt(s.timestamp, 3600)]  # 最近1小时

        _fresh = [s for s in recent_signals
                  if not getattr(s, 'stale', False)
                  and getattr(s, 'data_timestamp_status', 'unknown')
                  not in ('stale_unknown', 'stale')]
        return {
            "total_signals": len(self.signal_history),
            "recent_signals": len(recent_signals),
            # iter220B: fresh 只计源时间新鲜,未知/陈旧单列 degraded
            "fresh_signals": len(_fresh),
            "degraded_signals": len(recent_signals) - len(_fresh),
            "buy_signals": len([s for s in recent_signals if s.direction == "buy"]),
            "sell_signals": len([s for s in recent_signals if s.direction == "sell"]),
            "average_score": float(np.mean([s.score for s in recent_signals])) if recent_signals else None,
            "degraded": not recent_signals,
            "signal_types": list(set(s.signal_type.value for s in recent_signals))
        }
