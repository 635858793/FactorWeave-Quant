"""
分红送配数据服务

提供股票分红、送股、配股等信息的获取和缓存。
对标Wind/同花顺的专业级数据获取能力。
"""

import threading
import time  # HVD-241-P3-A: L110/122 使用 time.time() (R241 修复缺 import → 必现 NameError)
from typing import List, Dict, Any, Optional
from datetime import datetime
from dataclasses import dataclass
import pandas as pd
from loguru import logger

from .base_service import BaseService
from core.cache_freshness import is_fresh_ts


@dataclass
class DividendEvent:
    """分红事件"""
    symbol: str
    announcement_date: str
    dividend_date: Optional[str]
    cash_dividend: float  # 每股现金分红（元）
    stock_dividend: float  # 每股送股比例
    stock_split: float  # 每股转增比例 (AKShare field; name is historical)
    split_ratio: float  # 拆股比例
    bonus_shares: float  # 送转股比例
    rights_issue_price: Optional[float]  # 配股价
    
    @property
    def total_dividend_ratio(self) -> float:
        """送转比例合计（送股+转增；现金分红单位为元/股，不可与比例相加）"""
        bonus = self.stock_dividend + self.stock_split
        return bonus if bonus else self.bonus_shares


class DividendDataService(BaseService):
    """
    分红送配数据服务
    
    提供股票历史分红送配数据的获取和缓存。
    支持多种数据源：AKShare、Tushare等。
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
        
        super().__init__()
        self._initialized = True
        self._akshare = None
        self._init_data_sources()
        
        self._memory_cache: Dict[str, List[DividendEvent]] = {}
        self._memory_cache_time: Dict[str, float] = {}
        self._errors: Dict[str, str] = {}
        self._incomplete: Dict[str, str] = {}
        self.last_error = None
        self._cache_ttl = 7 * 24 * 3600
        
        self._hot_stocks = ['000001', '600000', '600519', '000002', '601318', '601941']
        self._preload_hot_stocks()
        
        logger.info("分红数据服务初始化完成")
    
    def _init_data_sources(self):
        """初始化数据源"""
        try:
            import akshare as ak
            self._akshare = ak
            logger.debug("AKShare数据源已加载")
        except ImportError:
            logger.warning("AKShare未安装，部分分红数据可能无法获取")
    
    def _preload_hot_stocks(self):
        """预加载热门股票分红数据"""
        def _preload():
            for symbol in self._hot_stocks:
                try:
                    self.get_dividend_data(symbol)
                except Exception as e:
                    logger.debug(f"预加载分红数据失败 {symbol}: {e}")
        
        threading.Thread(target=_preload, daemon=True).start()
    
    def get_dividend_data(self, symbol: str) -> List[DividendEvent]:
        """
        获取股票分红数据
        
        Args:
            symbol: 股票代码
            
        Returns:
            分红事件列表
        """
        if not symbol:
            return []
        
        symbol = self._normalize_symbol(symbol)
        if symbol in self._memory_cache:
            cache_time = self._memory_cache_time.get(symbol, 0)
            if is_fresh_ts(cache_time, self._cache_ttl):
                import copy as _c; return _c.deepcopy(list(self._memory_cache[symbol]))

        events = self._fetch_dividend_data(symbol)

        if events and symbol not in self._incomplete and symbol not in self._errors:
            max_cache = getattr(self, '_max_cache_size', 2000)
            if symbol not in self._memory_cache and len(self._memory_cache) >= max_cache and self._memory_cache_time:
                oldest = min(self._memory_cache_time, key=self._memory_cache_time.get)
                del self._memory_cache[oldest]
                del self._memory_cache_time[oldest]
            import copy as _c; self._memory_cache[symbol] = _c.deepcopy(list(events))
            self._memory_cache_time[symbol] = time.time()
        for _tbl in (self._errors, self._incomplete):
            while len(_tbl) > 2000:
                _tbl.pop(next(iter(_tbl)))
        import copy as _c; return _c.deepcopy(list(events))
    
    def _fetch_dividend_data(self, symbol: str) -> List[DividendEvent]:
        """按symbol记录错误/不完整,不用实例级last_error跨股清错"""
        events = []
        self._errors.pop(symbol, None); self._incomplete.pop(symbol, None)
        if self._akshare:
            try:
                events, incomplete = self._fetch_from_akshare(symbol)
                if incomplete:
                    self._incomplete[symbol] = incomplete
            except Exception as e:
                logger.error(f"从AKShare获取分红数据失败 {symbol}: {e}")
                self._errors[symbol] = str(e)
        else:
            self._errors[symbol] = 'akshare_unavailable'
        self.last_error = self._errors.get(symbol) or self._incomplete.get(symbol)
        return events

    @staticmethod
    def _normalize_symbol(symbol):
        from core.symbol_identity import a_share_market_code
        _m,_c=a_share_market_code(symbol)
        return _c  # 冲突/未知返'',不拿个股分红冒充指数

    def _symbol_error(self, symbol):
        sym = self._normalize_symbol(symbol)
        return self._errors.get(sym) or self._incomplete.get(sym)
    
    def _fetch_from_akshare(self, symbol: str):
        """返回(events, incomplete_reason);接口失败抛错不吞"""
        events = []; bad_rows = 0
        try:
            symbol_clean = self._normalize_symbol(symbol)
            if not symbol_clean:
                raise ValueError(f"分红标的身份冲突/未知拒绝: {symbol!r}")
            
            df = self._akshare.stock_dividend_cnftp(symbol=symbol_clean)
            
            if df is None:
                raise RuntimeError('akshare dividend returned None')
            if df.empty:
                return events, None
            
            seen = set()
            for row_dict in df.to_dict('records'):
                try:
                    # R3: str(None/NaT) -> 'None'/'NaT' truthy, later parse
                    # crash; normalize missing dates to '' and dedup.
                    def _d(v):
                        t = str(v).strip() if v is not None else ''
                        return '' if t.lower() in ('none', 'nat', 'nan', '<na>') else t[:10]
                    _ann, _div = _d(row_dict.get('公告日期')), _d(row_dict.get('分红送转日期'))
                    def _f(k):
                        v=row_dict.get(k)
                        if v is None: return 0.0
                        v=float(v)
                        if not __import__('math').isfinite(v): raise ValueError(f'{k}非有限')
                        return v
                    _vals={k:_f(k) for k in ('每股现金分红','每股送股比例','每股转增比例','拆股比例','送转股比例')}
                    _key = (_ann, _div, _vals['每股现金分红'], _vals['送转股比例'])
                    if _key in seen:
                        continue
                    seen.add(_key)
                    event = DividendEvent(
                        symbol=symbol,
                        announcement_date=_ann,
                        dividend_date=_div,
                        cash_dividend=_vals['每股现金分红'],
                        stock_dividend=_vals['每股送股比例'],
                        stock_split=_vals['每股转增比例'],
                        split_ratio=_vals['拆股比例'],
                        bonus_shares=_vals['送转股比例'],
                        rights_issue_price=None
                    )
                    events.append(event)
                except Exception as e:
                    bad_rows += 1
                    logger.warning(f"解析分红记录失败: {e}")
                    continue
            
            logger.debug(f"从AKShare获取 {symbol} 分红数据: {len(events)} 条 bad={bad_rows}")
        except Exception:
            raise
        incomplete = f'incomplete_rows={bad_rows}' if bad_rows else None
        return events, incomplete
    
    def _corp_actions(self, events, prices=None):
        """DividendEvents -> CorpActions (single mapping in quant_rules).

        With a price series, ref_close is the last close before each
        ex-date so cash dividends factor exactly; without prices the cash
        part cannot be factored and only the share-count part applies.
        """
        from core.quant_rules import (corp_action_from_dividend_event,
                                      parse_date)
        actions = []
        for e in events:
            ref = None
            if prices is not None and len(prices):
                ex = parse_date(getattr(e, 'dividend_date', None)
                                or e.announcement_date)
                prior = [float(prices.iloc[i])
                         for i, d in enumerate(prices.index)
                         if parse_date(d) < ex]
                ref = prior[-1] if prior else None
            actions.append(corp_action_from_dividend_event(e, ref_close=ref))
        return actions

    def get_adjustment_factor(self, symbol: str,
                             start_date: str,
                             end_date: str) -> pd.Series:
        """HFQ adjustment factor per calendar day in [start, end].

        Each event steps the factor once on its ex-date (the old loop
        re-multiplied every past event on every day: (1+r)^days, keyed to
        announcement date, cash dividends ignored).
        """
        from core.quant_rules import adjustment_factors
        events = self.get_dividend_data(symbol)
        days = pd.date_range(start=start_date, end=end_date, freq='D')
        _err = self._symbol_error(symbol)
        if _err:
            raise RuntimeError(f"分红数据获取失败/不完整,拒绝因子冒充完整复权: {_err}")
        if not events:
            return pd.Series([1.0] * len(days), index=days)
        factors = adjustment_factors(
            [d.date() for d in days], self._corp_actions(events), 'hfq')
        return pd.Series(factors, index=days)

    def _calculate_factor_from_event(self, event: DividendEvent) -> float:
        """Single-event HFQ multiplier (share-count part; cash needs a
        ref close, see _corp_actions with prices)."""
        from core.quant_rules import action_multiplier
        return action_multiplier(self._corp_actions([event])[0])

    def calculate_forward_adjustment(self, prices: pd.Series,
                                    symbol: str) -> pd.Series:
        """前复权： latest price unchanged, history scaled down."""
        return self._adjust(prices, symbol, 'qfq')

    def calculate_backward_adjustment(self, prices: pd.Series,
                                     symbol: str) -> pd.Series:
        """后复权： earliest price unchanged, later prices scaled up."""
        return self._adjust(prices, symbol, 'hfq')

    def _adjust(self, prices: pd.Series, symbol: str,
                adj_type: str) -> pd.Series:
        from core.quant_rules import adjustment_factors, parse_date
        events = self.get_dividend_data(symbol)
        _err = self._symbol_error(symbol)
        if _err:
            raise RuntimeError(f"分红数据获取失败/不完整,拒绝原价/部分事件冒充复权: {_err}")
        if not events or len(prices) == 0:
            return prices
        dates = [parse_date(d) for d in prices.index]
        order = sorted(range(len(dates)), key=lambda i: dates[i])
        sorted_dates = [dates[i] for i in order]
        factors_sorted = adjustment_factors(
            sorted_dates, self._corp_actions(events, prices), adj_type)
        factors = [0.0] * len(dates)
        for pos, idx in enumerate(order):
            factors[idx] = factors_sorted[pos]
        return prices * pd.Series(factors, index=prices.index)

    def clear_cache(self, symbol: Optional[str] = None):
        """
        清除缓存
        
        Args:
            symbol: 股票代码，如果为None则清除所有缓存
        """
        if symbol is not None and (not isinstance(symbol,str) or not symbol.strip()):
            raise ValueError('symbol须非空字符串或None(全清)')
        if symbol is not None:
            symbol = self._normalize_symbol(symbol)  # 与get同口径,否则sh600519删不掉600519
            self._memory_cache.pop(symbol, None)
            self._memory_cache_time.pop(symbol, None)
            self._errors.pop(symbol, None); self._incomplete.pop(symbol, None)
        else:
            self._memory_cache.clear(); self._memory_cache_time.clear()
            self._errors.clear(); self._incomplete.clear()
        
        logger.info(f"分红数据缓存已清除: {symbol or '全部'}")


_dividend_service_instance = None
_dividend_service_lock = threading.Lock()


def get_dividend_service() -> DividendDataService:
    """获取分红数据服务单例"""
    global _dividend_service_instance
    
    if _dividend_service_instance is None:
        with _dividend_service_lock:
            if _dividend_service_instance is None:
                _dividend_service_instance = DividendDataService()
    
    return _dividend_service_instance
