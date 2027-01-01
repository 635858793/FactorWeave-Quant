import math
import pandas as pd
from core.bool_parsing import strict_bool
from loguru import logger

logger = logger.bind(module=__name__)


class SignalGenerator:
    """策略信号生成器，桥接 backtest 与 core/strategy 系统"""

    def __init__(self):
        self._registry = None
        self._engine = None

    def _ensure_initialized(self):
        if self._registry is None:
            from core.strategy.strategy_registry import get_strategy_registry
            self._registry = get_strategy_registry()
        if self._engine is None:
            from core.strategy.strategy_engine import get_strategy_engine
            self._engine = get_strategy_engine()

    def generate_signals(self, kdata: pd.DataFrame, strategy: str,
                         strategy_params: dict = None) -> pd.DataFrame:
        self._ensure_initialized()
        kdata = kdata.copy()
        kdata['signal'] = 0

        try:
            # 身份检查先于信号非空:空信号不得冒充完整无信号回测
            _kid=None; _kfull=None
            for _idc in ('code','symbol','stock_code','ts_code'):
                if _idc in kdata.columns:
                    _vals=[str(v).strip().upper() for v in kdata[_idc] if str(v).strip() and str(v).strip().lower() not in ('nan','none','<na>')]
                    if len(_vals)!=len(kdata) or len(set(_vals))!=1: raise RuntimeError('kdata身份缺失或多标的')
                    from core.symbol_identity import symbols_match as _sm
                    if _kfull is not None and not _sm(_vals[0],_kfull): raise RuntimeError('kdata身份列冲突')
                    if _kfull is None or '.' in _vals[0]: _kfull=_vals[0]
                    _kid=_kfull.split('.')[0]
            if _kid is None: raise RuntimeError('kdata无身份列,信号标的不可核')
            # strategy_params 必须传到引擎 (旧版收了参数直接丢弃, 回测恒默认参数)
            signals, exec_info = self._engine.execute_strategy(
                strategy, kdata, use_cache=True, save_to_db=False,
                params=strategy_params or None
            )
            if not strict_bool(exec_info.get('success')):
                raise RuntimeError(
                    f"策略信号生成失败: {strategy}: {exec_info.get('error_message')}")
            if strict_bool(exec_info.get('degraded')) or strict_bool(exec_info.get('partial')):
                raise RuntimeError(f"策略信号降级/部分结果拒绝冒充完整: {strategy}")
            if signals:
                _dropped = _unknown = 0
                for s in signals:
                    _md=getattr(s,'metadata',None) or {}
                    from core.symbol_identity import symbols_match as _sm2
                    _sids=[getattr(s,'symbol',None)]+[_md.get(k) for k in ('symbol','code','stock_code','ts_code')]
                    _sids=[str(x) for x in _sids if x]
                    if _kid and (not _sids or any(not _sm2(x,_kfull) for x in _sids)):
                        raise RuntimeError(f"信号标的串号 {_sids} vs {_kid}")
                    if getattr(s,'strategy_name',None) and str(s.strategy_name)!=str(strategy):
                        raise RuntimeError(f"信号策略串号 {s.strategy_name} vs {strategy}")
                    _cf=getattr(s,'confidence',None)
                    if isinstance(_cf,bool) or not isinstance(_cf,(int,float)) or not math.isfinite(_cf) or not (0<=_cf<=1):
                        raise RuntimeError('信号confidence非有限或越界')
                    _pr=getattr(s,'price',None)
                    if isinstance(_pr,bool) or not isinstance(_pr,(int,float)) or not math.isfinite(_pr) or _pr<=0:
                        raise RuntimeError('信号price非有限正数')
                    if s.timestamp not in kdata.index:
                        _dropped += 1; continue
                    if 'close' in kdata.columns:
                        _bar=float(kdata.loc[s.timestamp,'close'])
                        if not math.isfinite(_bar) or _bar<=0 or abs(_pr-_bar)/_bar>0.2:
                            raise RuntimeError('信号price与bar收盘偏差过大')
                    if True:
                        sig_val = s.signal_type.value.lower() if hasattr(s.signal_type, 'value') else str(s.signal_type).lower()
                        if sig_val in ('buy', 'strong_buy'):
                            signal_val = 1
                        elif sig_val in ('sell', 'strong_sell', 'close_long'):
                            signal_val = -1
                        elif sig_val == 'close_short':
                            signal_val = 1
                        elif sig_val in ('hold', 'none', 'neutral', '0'):
                            signal_val = 0
                        else:
                            _unknown += 1; continue
                        _existing = kdata.loc[s.timestamp, 'signal']
                        if _existing != 0 and _existing != signal_val:
                            raise RuntimeError(f"同时间戳信号冲突: {s.timestamp} {_existing} vs {signal_val}")
                        kdata.loc[s.timestamp, 'signal'] = signal_val
                if _dropped or _unknown:
                    raise RuntimeError(
                        f"信号对齐丢弃{_dropped}个/未知类型{_unknown}个,拒绝partial冒充完整")
        except Exception as e:
            # R6: zero-signal fallback fabricated a flat backtest.
            logger.error(f"信号生成失败 [{strategy}]: {e}")
            raise RuntimeError(f"策略信号生成失败: {strategy}: {e}") from e

        return kdata