"""
复权计算引擎

提供专业的复权计算功能，对标Wind/同花顺的复权精度。
当数据源不提供复权数据时，使用此模块进行本地计算。
"""

import threading
from typing import Optional, Dict, Any
import pandas as pd
import numpy as np
from loguru import logger

from core.services.dividend_data_service import get_dividend_service, DividendEvent


def _with_cash(event, cash):
    """Copy of a dividend event with corrected per-share cash."""
    import copy
    clone = copy.copy(event)
    clone.cash_dividend = cash
    return clone


class AdjustmentCalculator:
    """
    复权计算引擎
    
    对标专业软件的复权计算精度。
    当数据源不提供复权数据时，使用此模块进行本地计算。
    """
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance
    
    def __init__(self):
        if hasattr(self, '_initialized'):
            return
        
        self._initialized = True
        self._dividend_service = get_dividend_service()
        
        logger.info("复权计算引擎初始化完成")
    
    def calculate_adjustment(self, 
                           kdata: pd.DataFrame, 
                           symbol: str, 
                           adj_type: str = 'qfq') -> pd.DataFrame:
        """
        计算复权价格
        
        Args:
            kdata: K线数据DataFrame（包含close列）
            symbol: 股票代码
            adj_type: 复权类型 ('qfq' 前复权, 'hfq' 后复权)
            
        Returns:
            带有复权价格的DataFrame
        """
        if kdata is None or kdata.empty:
            return kdata
        
        if 'close' not in kdata.columns:
            logger.warning("K线数据缺少close列，无法计算复权")
            result = kdata.copy()
            result['adj_type'] = 'none'; result['adj_source'] = 'error_no_close'
            return result
        
        if adj_type == 'none':
            result = kdata.copy()
            result['adj_close'] = result['close']
            result['adj_factor'] = 1.0
            if 'volume' in result.columns:
                result['volume_adj_note']='unadjusted_volume'
            result['adj_type'] = adj_type
            result['adj_source'] = 'none'
            return result
        
        result = kdata.copy()
        
        try:
            events = self._dividend_service.get_dividend_data(symbol)
            _err = self._dividend_service._symbol_error(symbol) if hasattr(self._dividend_service,'_symbol_error') else None
            if _err:
                raise RuntimeError(f"分红失败/不完整: {_err}")
            if not events:
                logger.debug(f"{symbol} 无分红数据，使用不复权价格")
                result['adj_close'] = result['close']
                result['adj_factor'] = 1.0
                if 'volume' in result.columns:
                    result['volume_adj_note']='unadjusted_volume'
                result['adj_type'] = 'none'
                result['adj_source'] = 'no_events'
                return result
            
            result = self._apply_adjustment(result, events, adj_type)
            
        except Exception as e:
            logger.error(f"复权计算失败 {symbol}: {e}")
            result['adj_close'] = result['close']
            result['adj_factor'] = 1.0
            result['adj_type'] = 'none'
            result['adj_source'] = 'error'
        
        return result
    
    def _apply_adjustment(self, kdata, events: list, adj_type: str):
        """Each corporate action applied once from its ex-date (dividend_date,
        fallback announcement_date). HFQ factor steps up; QFQ normalised so
        latest price unchanged. Fixes prior bug: all past events re-multiplied
        on every date ((1+r)^n), qfq/hfq inverted, index assumed dates."""
        from core.quant_rules import (adjustment_factors,
                                      corp_action_from_dividend_event,
                                      parse_date)
        result = kdata.copy()
        if 'date' in result.columns:
            dates = [parse_date(d) for d in result['date']]
        elif 'trade_date' in result.columns:
            dates = [parse_date(d) for d in result['trade_date']]
        else:
            dates = [parse_date(d) for d in result.index]
        closes = [float(c) for c in result['close']]
        actions, approx, seen = [], False, set()
        for e in events:
          try:
            if not getattr(e,'dividend_date',None):
                approx=True; continue  # no ex-date: never substitute announcement
            ex = parse_date(e.dividend_date)
            # Ref close = last bar strictly before ex-date, by date (not
            # by row order, which broke on unsorted input).
            prior = [(d, c) for d, c in zip(dates, closes) if d < ex]
            ref = max(prior)[1] if prior else None
            cash = float(getattr(e, 'cash_dividend', 0) or 0)
            # dividend service stores per-share; guard legacy per-10 values > ref
            if ref and cash > ref:
                cash = cash / 10.0
                e = _with_cash(e, cash)
            if cash and not ref:
                approx = True
            # Single field mapping (no double-counted 转增, no invented
            # rights issue): core.quant_rules.corp_action_from_dividend_event
            _a=corp_action_from_dividend_event(e, ref_close=ref)
            _k=(_a.ex_date,_a.cash_per_share,_a.bonus_ratio,_a.rights_ratio)
            if _k not in seen:
                seen.add(_k); actions.append(_a)
          except Exception as _e:
            approx=True; logger.warning(f'跳过坏分红事件: {_e}')
        factors = adjustment_factors(dates, actions, adj_type)
        result['adj_factor'] = factors
        result['adj_close'] = [c * f for c, f in zip(closes, factors)]
        for col in ('open', 'high', 'low'):
            if col in result.columns:
                result[f'adj_{col}'] = [float(v) * f for v, f in zip(result[col], factors)]
        if 'volume' in result.columns:
            result['volume_adj_note']='unadjusted_volume'
        result['adj_type'] = adj_type
        result['adj_source'] = 'calculated_approx_no_ref' if approx else 'calculated'
        return result

    def batch_calculate(self, 
                       kdata_dict: Dict[str, pd.DataFrame], 
                       adj_type: str = 'qfq') -> Dict[str, pd.DataFrame]:
        """
        批量计算复权
        
        Args:
            kdata_dict: {symbol: DataFrame} 字典
            adj_type: 复权类型
            
        Returns:
            {symbol: DataFrame} 字典（已计算复权）
        """
        results = {}
        
        for symbol, kdata in kdata_dict.items():
            results[symbol] = self.calculate_adjustment(kdata, symbol, adj_type)
        
        return results
    
    def verify_adjustment(self, 
                        original: pd.DataFrame, 
                        adjusted: pd.DataFrame,
                        adj_type: str) -> Dict[str, Any]:
        """
        验证复权计算的正确性
        
        Args:
            original: 原始K线数据
            adjusted: 复权后K线数据
            adj_type: 复权类型
            
        Returns:
            验证结果字典
        """
        if 'adj_close' not in adjusted.columns:
            return {
                'valid': False,
                'error': '缺少adj_close列'
            }
        
        if original.empty or adjusted.empty:
            return {
                'valid': False,
                'error': '数据为空'
            }
        
        if len(original) != len(adjusted):
            return {
                'valid': False,
                'error': f'数据长度不匹配: {len(original)} vs {len(adjusted)}'
            }
        
        price_diff = (adjusted['adj_close'].values - original['close'].values)
        # R3: verify factor monotonicity (HFQ non-decreasing, QFQ
        # non-decreasing too since normalised HFQ); price_diff sign flips
        # with price level and gave false invalid/valid.
        if 'adj_factor' in adjusted.columns:
            f = np.asarray(adjusted['adj_factor'].values, dtype=float)
            is_increasing = bool(np.all(np.diff(f) >= -1e-12)) and bool(np.all(f > 0))
            expected_direction = 'factor_non_decreasing'
        else:
            ratio = adjusted['adj_close'].values / original['close'].values
            is_increasing = bool(np.all(np.diff(ratio) >= -1e-9))
            expected_direction = 'factor_non_decreasing'
        
        return {
            'valid': bool(is_increasing),
            'adj_type': adj_type,
            'expected_direction': expected_direction,
            'price_diff_stats': {
                'mean': float(np.mean(price_diff)),
                'std': float(np.std(price_diff)),
                'min': float(np.min(price_diff)),
                'max': float(np.max(price_diff))
            }
        }


_adjustment_calculator_instance = None
_adjustment_calculator_lock = threading.Lock()


def get_adjustment_calculator() -> AdjustmentCalculator:
    """获取复权计算器单例"""
    global _adjustment_calculator_instance
    
    if _adjustment_calculator_instance is None:
        with _adjustment_calculator_lock:
            if _adjustment_calculator_instance is None:
                _adjustment_calculator_instance = AdjustmentCalculator()
    
    return _adjustment_calculator_instance
