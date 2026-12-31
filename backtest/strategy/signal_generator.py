import pandas as pd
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
            # strategy_params 必须传到引擎 (旧版收了参数直接丢弃, 回测恒默认参数)
            signals, exec_info = self._engine.execute_strategy(
                strategy, kdata, use_cache=True, save_to_db=False,
                params=strategy_params or None
            )
            if not exec_info.get('success'):
                raise RuntimeError(
                    f"策略信号生成失败: {strategy}: {exec_info.get('error_message')}")
            if exec_info.get('degraded') or exec_info.get('partial'):
                raise RuntimeError(f"策略信号降级/部分结果拒绝冒充完整: {strategy}")
            if signals:
                _dropped = _unknown = 0
                for s in signals:
                    if s.timestamp not in kdata.index:
                        _dropped += 1; continue
                    if True:
                        sig_val = s.signal_type.value.lower() if hasattr(s.signal_type, 'value') else str(s.signal_type).lower()
                        if sig_val in ('buy', 'strong_buy'):
                            signal_val = 1
                        elif sig_val in ('sell', 'strong_sell'):
                            signal_val = -1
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