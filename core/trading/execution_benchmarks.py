#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易执行基准计算模块
实现TWAP、VWAP等基准价格计算逻辑
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta
from loguru import logger

class ExecutionBenchmarks:
    """交易执行基准计算器"""

    def __init__(self):
        self.logger = logger.bind(module=self.__class__.__name__)

    def calculate_twap(self, kdata: pd.DataFrame, start_time: datetime,
                       end_time: datetime, expected_bars=None) -> Optional[float]:
        self.last_twap_degraded = None; self.last_twap_coverage = None
        """
        计算时间加权平均价格 (TWAP)

        Args:
            kdata: K线数据，包含时间、开高低收等字段
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            float: TWAP价格
        """
        try:
            if kdata.empty:
                return None

            # 确保数据按时间排序
            if 'datetime' in kdata.columns:
                kdata = kdata.sort_values('datetime')
                time_col = 'datetime'
            elif 'date' in kdata.columns:
                kdata = kdata.sort_values('date')
                time_col = 'date'
            else:
                self.logger.warning("K线数据缺少时间字段")
                return None

            # 筛选时间范围内的数据
            _times=pd.to_datetime(kdata[time_col],errors='coerce')
            _raw_total=len(kdata)
            mask = (_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))
            filtered_data = kdata[mask].copy(); filtered_data['_t']=_times[mask]
            _dup=int(filtered_data.duplicated(subset=['_t']).sum())
            filtered_data=filtered_data.drop_duplicates(subset=['_t'],keep='last')
            if filtered_data.empty:
                self.last_twap_degraded='empty_window'; return None
            # 计算每个时间段的典型价格 (High + Low + Close) / 3
            if all(col in filtered_data.columns for col in ['high', 'low', 'close']):
                typical_prices = (filtered_data['high'] + filtered_data['low'] + filtered_data['close']) / 3
            elif 'close' in filtered_data.columns:
                typical_prices = filtered_data['close']
            else:
                self.logger.warning("K线数据缺少价格字段")
                return None

            _total_bars = len(filtered_data)+_dup+int(_times.isna().sum())
            typical_prices = pd.to_numeric(typical_prices,errors='coerce')
            typical_prices = typical_prices[np.isfinite(typical_prices) & (typical_prices > 0)]
            _span=(filtered_data['_t'].max()-filtered_data['_t'].min()).total_seconds()
            _win=max((pd.Timestamp(end_time)-pd.Timestamp(start_time)).total_seconds(),1)
            _span_cov=min(1.0,_span/_win) if len(filtered_data)>1 else 0.0
            self.last_twap_coverage = min(len(typical_prices)/max(_total_bars,int(expected_bars) if expected_bars else 0) if _total_bars else 0.0,_span_cov if _win>86400*0.2 else 1.0)
            if typical_prices.empty or self.last_twap_coverage < 0.5:
                self.last_twap_degraded = 'insufficient_coverage'
                return None
            # 计算时间权重（假设每个K线时间段相等）
            twap = typical_prices.mean()

            self.logger.debug(f"TWAP计算完成: {twap:.4f}, 数据点数: {len(filtered_data)}")
            return float(twap)

        except Exception as e:
            self.logger.error(f"TWAP计算失败: {e}")
            return None

    def calculate_vwap(self, kdata: pd.DataFrame, start_time: datetime,
                       end_time: datetime, expected_bars=None) -> Optional[float]:
        self.last_vwap_degraded = None; self.last_vwap_coverage = None
        """
        计算成交量加权平均价格 (VWAP)

        Args:
            kdata: K线数据，包含时间、价格、成交量等字段
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            float: VWAP价格
        """
        try:
            if kdata.empty:
                return None

            # 确保数据按时间排序
            if 'datetime' in kdata.columns:
                kdata = kdata.sort_values('datetime')
                time_col = 'datetime'
            elif 'date' in kdata.columns:
                kdata = kdata.sort_values('date')
                time_col = 'date'
            else:
                self.logger.warning("K线数据缺少时间字段")
                return None

            # 筛选时间范围内的数据
            _times=pd.to_datetime(kdata[time_col],errors='coerce')
            mask = (_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))
            filtered_data = kdata[mask].copy(); filtered_data['_t']=_times[mask]
            _dup=int(filtered_data.duplicated(subset=['_t']).sum()); _nat=int(_times.isna().sum())
            filtered_data=filtered_data.drop_duplicates(subset=['_t'],keep='last')
            if filtered_data.empty:
                self.last_vwap_degraded='empty_window'; return None
            # 检查必要字段
            if 'volume' not in filtered_data.columns:
                self.logger.warning("K线数据缺少成交量字段,VWAP未评估不以TWAP冒充")
                self.last_vwap_degraded = 'missing_volume'
                return None

            # 计算典型价格
            if all(col in filtered_data.columns for col in ['high', 'low', 'close']):
                typical_prices = (pd.to_numeric(filtered_data['high'],errors='coerce') + pd.to_numeric(filtered_data['low'],errors='coerce') + pd.to_numeric(filtered_data['close'],errors='coerce')) / 3
            elif 'close' in filtered_data.columns:
                typical_prices = pd.to_numeric(filtered_data['close'],errors='coerce')
            else:
                self.logger.warning("K线数据缺少价格字段"); self.last_vwap_degraded='missing_price'; return None

            # 计算VWAP = Σ(典型价格 × 成交量) / Σ(成交量)
            volumes = pd.to_numeric(filtered_data['volume'],errors='coerce')

            # 过滤零成交量的数据
            valid_mask = (volumes > 0) & np.isfinite(volumes) & np.isfinite(typical_prices) & (typical_prices > 0)
            if not valid_mask.any():
                self.logger.warning("所有数据成交量为零,VWAP未评估不以TWAP冒充")
                self.last_vwap_degraded = 'zero_volume'
                return None

            _pos_vol=volumes[(volumes>0)&np.isfinite(volumes)]
            self.last_vwap_coverage = float(volumes[valid_mask].sum()/_pos_vol.sum()) if len(_pos_vol) and _pos_vol.sum()>0 else 0.0
            self.last_vwap_bar_coverage = float(valid_mask.sum())/max(len(filtered_data)+_dup+_nat,int(expected_bars) if expected_bars else 0) if len(filtered_data) else 0.0
            if self.last_vwap_coverage < 0.5 or self.last_vwap_bar_coverage < 0.5:
                self.last_vwap_degraded = 'insufficient_coverage'
                return None
            valid_prices = typical_prices[valid_mask]
            valid_volumes = volumes[valid_mask]

            # 计算VWAP
            total_value = (valid_prices * valid_volumes).sum()
            total_volume = valid_volumes.sum()

            if not total_volume or not np.isfinite(total_volume):
                return None

            vwap = total_value / total_volume

            self.logger.debug(f"VWAP计算完成: {vwap:.4f}, 总成交量: {total_volume}")
            return float(vwap)

        except Exception as e:
            self.logger.error(f"VWAP计算失败: {e}")
            return None

    def calculate_execution_deviation(self, execution_price: float,
                                      benchmark_price: float) -> Optional[float]:
        """
        计算执行偏差

        Args:
            execution_price: 实际执行价格
            benchmark_price: 基准价格

        Returns:
            float: 执行偏差（百分比）
        """
        try:
            if not benchmark_price or not np.isfinite(benchmark_price) or benchmark_price <= 0 \
                    or not np.isfinite(execution_price) or execution_price <= 0:
                return None  # 无基准未知,不报0偏差完美执行

            deviation = ((execution_price - benchmark_price) / benchmark_price) * 100
            return float(deviation)

        except Exception as e:
            self.logger.error(f"执行偏差计算失败: {e}")
            return None

    def calculate_implementation_shortfall(self, decision_price: float,
                                           execution_price: float,
                                           shares: int) -> Dict[str, float]:
        """
        计算实施缺口 (Implementation Shortfall)

        Args:
            decision_price: 决策价格
            execution_price: 执行价格
            shares: 股数

        Returns:
            Dict[str, float]: 实施缺口分析结果
        """
        try:
            if not decision_price or not np.isfinite(decision_price) or decision_price <= 0 or not shares \
                    or isinstance(shares, bool) or not np.isfinite(shares) or shares <= 0 \
                    or not np.isfinite(execution_price) or execution_price <= 0:
                return {
                    'implementation_shortfall': None,
                    'shortfall_bps': None,
                    'shortfall_amount': None
                }

            # 计算实施缺口
            shortfall_per_share = execution_price - decision_price
            total_shortfall = shortfall_per_share * shares

            # 转换为基点 (basis points)
            shortfall_bps = (shortfall_per_share / decision_price) * 10000

            # 计算百分比
            shortfall_pct = (shortfall_per_share / decision_price) * 100

            result = {
                'implementation_shortfall': float(shortfall_pct),
                'shortfall_bps': float(shortfall_bps),
                'shortfall_amount': float(total_shortfall)
            }

            self.logger.debug(f"实施缺口计算完成: {shortfall_pct:.4f}%")
            return result

        except Exception as e:
            self.logger.error(f"实施缺口计算失败: {e}")
            return {
                'implementation_shortfall': None,
                'shortfall_bps': None,
                'shortfall_amount': None
            }

    def calculate_market_impact(self, pre_trade_price: float,
                                post_trade_price: float,
                                trade_volume: int,
                                avg_daily_volume: int) -> Dict[str, float]:
        """
        计算市场冲击

        Args:
            pre_trade_price: 交易前价格
            post_trade_price: 交易后价格
            trade_volume: 交易量
            avg_daily_volume: 平均日成交量

        Returns:
            Dict[str, float]: 市场冲击分析结果
        """
        try:
            if not pre_trade_price or not np.isfinite(pre_trade_price) or pre_trade_price <= 0 or not avg_daily_volume \
                    or isinstance(trade_volume, bool) or not np.isfinite(trade_volume) or trade_volume < 0 \
                    or isinstance(avg_daily_volume, bool) or not np.isfinite(avg_daily_volume) or avg_daily_volume <= 0 \
                    or not np.isfinite(post_trade_price) or post_trade_price <= 0:
                return {
                    'market_impact': None,
                    'impact_bps': None,
                    'participation_rate': None
                }

            # 计算价格冲击
            price_impact = ((post_trade_price - pre_trade_price) / pre_trade_price) * 100

            # 转换为基点
            impact_bps = price_impact * 100

            # 计算参与率
            participation_rate = (trade_volume / avg_daily_volume) * 100 if avg_daily_volume > 0 else 0

            result = {
                'market_impact': float(price_impact),
                'impact_bps': float(impact_bps),
                'participation_rate': float(participation_rate)
            }

            self.logger.debug(f"市场冲击计算完成: {price_impact:.4f}%")
            return result

        except Exception as e:
            self.logger.error(f"市场冲击计算失败: {e}")
            return {
                'market_impact': None,
                'impact_bps': None,
                'participation_rate': None
            }

    def get_benchmark_prices(self, symbol: str, start_time: datetime,
                             end_time: datetime) -> Dict[str, float]:
        """
        获取指定时间段的基准价格

        Args:
            symbol: 股票代码
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            Dict[str, float]: 基准价格字典
        """
        try:
            # 尝试从数据管理器获取K线数据
            from core.services.unified_data_manager import UnifiedDataManager, get_unified_data_manager

            data_manager = get_unified_data_manager()
            kdata = data_manager.get_kdata(
                symbol=symbol,
                start_date=start_time.strftime('%Y-%m-%d'),
                end_date=end_time.strftime('%Y-%m-%d'),
                period='1m'  # 使用1分钟数据计算更精确的基准
            )

            if kdata is None or kdata.empty:
                self.logger.warning(f"无法获取{symbol}的K线数据")
                return {
                    'twap': None,
                    'vwap': None,
                    'open': None,
                    'close': None,
                    'high': None,
                    'low': None
                }

            # 计算各种基准价格
            _exp=min(int((pd.Timestamp(end_time)-pd.Timestamp(start_time)).total_seconds()//60)+1,240) if pd.Timestamp(start_time).date()==pd.Timestamp(end_time).date() else None
            twap = self.calculate_twap(kdata, start_time, end_time, expected_bars=_exp)
            vwap = self.calculate_vwap(kdata, start_time, end_time, expected_bars=_exp)

            # 获取开高低收价格:与TWAP/VWAP同一时间窗,窗口外价格不污染基准
            _win = kdata
            for _tc in ('datetime','date','timestamp','time'):
                if _tc in kdata.columns:
                    _times = pd.to_datetime(kdata[_tc], errors='coerce')
                    _win = kdata[(_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))].copy()
                    _win = _win.assign(_t=_times[(_times >= pd.Timestamp(start_time)) & (_times <= pd.Timestamp(end_time))]).sort_values('_t')
                    break
            if _win is kdata and isinstance(kdata.index, pd.DatetimeIndex):
                _win = kdata[(kdata.index >= pd.Timestamp(start_time)) & (kdata.index <= pd.Timestamp(end_time))].sort_index()
            elif _win is kdata:
                _win = kdata.iloc[0:0]  # 无时间轴不得拿全表冒充窗口基准
            first_row = _win.iloc[0] if len(_win) > 0 else None
            last_row = _win.iloc[-1] if len(_win) > 0 else None

            def _pos(v):
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return None
                return v if np.isfinite(v) and v > 0 else None
            open_price = _pos(first_row['open']) if first_row is not None and 'open' in first_row else None
            close_price = _pos(last_row['close']) if last_row is not None and 'close' in last_row else None
            high_price = _pos(_win['high'].max()) if 'high' in _win.columns and len(_win) else None
            low_price = _pos(_win['low'].min()) if 'low' in _win.columns and len(_win) else None

            result = {
                'twap': twap, 'twap_coverage': getattr(self,'last_twap_coverage',None), 'twap_degraded': getattr(self,'last_twap_degraded',None),
                'vwap': vwap, 'vwap_coverage': getattr(self,'last_vwap_coverage',None), 'vwap_bar_coverage': getattr(self,'last_vwap_bar_coverage',None), 'vwap_degraded': getattr(self,'last_vwap_degraded',None),
                'open': open_price,
                'close': close_price,
                'high': high_price,
                'low': low_price
            }

            self.logger.info(f"基准价格计算完成: {symbol}, TWAP={twap}, VWAP={vwap}")
            return result

        except Exception as e:
            self.logger.error(f"基准价格获取失败: {e}")
            return {
                'twap': None,
                'vwap': None,
                'open': None,
                'close': None,
                'high': None,
                'low': None
            }

# 全局实例
_execution_benchmarks = None

def get_execution_benchmarks() -> ExecutionBenchmarks:
    """获取执行基准计算器实例"""
    global _execution_benchmarks
    if _execution_benchmarks is None:
        _execution_benchmarks = ExecutionBenchmarks()
    return _execution_benchmarks
