import numpy as np
import pandas as pd

from core.indicator_service import calculate_indicator, get_indicator_metadata, get_all_indicators_metadata
from loguru import logger

class MarketEnvironment:
    """
    市场环境判断模块
    完全脱离 hikyuu 依赖，实现市场环境分析
    """

    def __init__(self, params=None):
        # 设置默认参数
        self.params = {
            "ma_short": 5,           # 短期均线周期
            "ma_mid": 20,            # 中期均线周期
            "ma_long": 60,           # 长期均线周期
            "volatility_window": 20,  # 波动率计算窗口
            "trend_window": 50,      # 趋势计算窗口
            "volume_ma": 20,         # 成交量均线周期
            "rsi_period": 14,        # RSI周期
            "macd_fast": 12,         # MACD快线周期
            "macd_slow": 26,         # MACD慢线周期
            "macd_signal": 9,        # MACD信号线周期
            "boll_period": 20,       # 布林带周期
            "boll_width": 2,         # 布林带宽度
            "atr_period": 14,        # ATR周期
            "cci_period": 14,        # CCI周期
            "volatility_threshold": 0.02,  # 波动率阈值
            "trend_threshold": 0.02,       # 趋势强度阈值
            "volume_threshold": 1.5        # 成交量阈值
        }
        
        # 更新用户提供的参数(白名单+有限域校验,拼写错误拒绝假应用)
        if params:
            if not isinstance(params, dict):
                raise ValueError(f"params须dict: {type(params).__name__}")
            for _k, _v in params.items():
                self._validate_param(_k, _v)
            self.params.update(params)

        # 初始化市场状态(degraded/last_error显式披露未评估原因)
        self.degraded = False
        self.last_error = None
        self.market_state = self._unknown_state()
        
    _INT_PARAMS = {"ma_short","ma_mid","ma_long","volatility_window","trend_window",
                   "volume_ma","rsi_period","macd_fast","macd_slow","macd_signal",
                   "boll_period","atr_period","cci_period"}
    _FLOAT_PARAMS = {"boll_width","volatility_threshold","trend_threshold","volume_threshold"}

    def _validate_param(self, name, value):
        import math as _m
        if name in self._INT_PARAMS:
            if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 1000):
                raise ValueError(f"参数{name}须1..1000整数: {value!r}")
        elif name in self._FLOAT_PARAMS:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not _m.isfinite(value) or value <= 0:
                raise ValueError(f"参数{name}须有限正数: {value!r}")
        else:
            raise ValueError(f"未知市场环境参数拒绝假应用: {name!r}")

    def set_param(self, name, value):
        """设置参数(白名单+域校验)"""
        self._validate_param(name, value)
        self.params[name] = value
        
    def get_param(self, name, default=None):
        """获取参数"""
        return self.params.get(name, default)

    def _unknown_state(self, error=None):
        return {'trend': 'unknown', 'volatility': 'unknown',
                'volume': 'unknown', 'strength': None, 'regime': 'unknown',
                'degraded': error is not None,
                'last_error': str(error) if error is not None else None}

    def _mark_degraded(self, error):
        self.degraded = True
        self.last_error = str(error)
        self.market_state['degraded'] = True
        self.market_state['last_error'] = str(error)

    @staticmethod
    def _indicator_series(result, column):
        """指标服务返含OHLCV的DataFrame,按真实列名取Series。

        列缺失显式抛错(调用方标degraded),不得拿open列冒充指标
        或静默恒unknown无披露(iter209)。
        """
        if isinstance(result, pd.Series):
            return result
        if isinstance(result, pd.DataFrame):
            if column not in result.columns:
                raise ValueError(
                    f'指标列缺失: {column}, 实际列={list(result.columns)}')
            return result[column]
        raise ValueError(f'指标结果类型非法: {type(result).__name__}')

    @staticmethod
    def _indicator_frame(result, columns):
        if isinstance(result, pd.DataFrame):
            _missing = [c for c in columns if c not in result.columns]
            if _missing:
                raise ValueError(
                    f'指标列缺失: {_missing}, 实际列={list(result.columns)}')
            return result[list(columns)]
        raise ValueError(f'指标结果类型非法: {type(result).__name__}')

    def analyze(self, data):
        """分析市场环境
        
        Args:
            data: pandas DataFrame 包含 OHLCV 数据
            
        Returns:
            bool: 是否适合交易
        """
        self.degraded = False
        self.last_error = None
        try:
            # 1. 计算技术指标
            indicators = self._calculate_indicators(data)

            if not indicators:
                logger.warning("指标计算失败，市场环境未知，不适合交易")
                self.market_state = self._unknown_state(
                    self.last_error or 'indicator_calculation_failed')
                self.degraded = True
                self.last_error = self.market_state['last_error']
                return False

            # 2. 分析市场状态
            self._analyze_trend(indicators)
            self._analyze_volatility(indicators)
            self._analyze_volume(indicators)
            self._analyze_market_regime(indicators)

            # 3. 综合判断市场环境
            return self._judge_market_environment()

        except Exception as e:
            logger.error(f"市场环境分析错误: {str(e)}")
            self.market_state = self._unknown_state(e)
            self.degraded = True
            self.last_error = str(e)
            return False  # 未知不放行,陈旧状态清除

    def _calculate_indicators(self, data):
        """计算技术指标
        
        Args:
            data: pandas DataFrame 包含 OHLCV 数据
        """
        try:
            if not isinstance(data, pd.DataFrame) or 'close' not in data.columns:
                logger.error("数据格式不正确，需要包含 OHLCV 字段的 DataFrame")
                self._mark_degraded('invalid_ohlcv_dataframe')
                return {}
                
            # 计算移动平均线
            ma_short = self._indicator_series(calculate_indicator(
                'MA', data, timeperiod=self.get_param("ma_short")), 'MA')
            ma_mid = self._indicator_series(calculate_indicator(
                'MA', data, timeperiod=self.get_param("ma_mid")), 'MA')
            ma_long = self._indicator_series(calculate_indicator(
                'MA', data, timeperiod=self.get_param("ma_long")), 'MA')
            
            # 计算 MACD
            macd = self._indicator_frame(calculate_indicator('MACD', data,
                fastperiod=self.get_param("macd_fast"),
                slowperiod=self.get_param("macd_slow"),
                signalperiod=self.get_param("macd_signal")),
                ('MACD', 'MACDSignal', 'MACDHist'))
            
            # 计算 RSI
            rsi = self._indicator_series(calculate_indicator(
                'RSI', data, timeperiod=self.get_param("rsi_period")), 'RSI')
            
            # 计算布林带
            boll = self._indicator_frame(calculate_indicator('BOLL', data,
                timeperiod=self.get_param("boll_period"),
                nbdevup=float(self.get_param("boll_width")),
                nbdevdn=float(self.get_param("boll_width"))),
                ('BBUpper', 'BBMiddle', 'BBLower'))
            
            # 计算 ATR
            atr = self._indicator_series(calculate_indicator(
                'ATR', data, timeperiod=self.get_param("atr_period", 14)), 'ATR')
            
            # 计算 OBV
            obv = self._indicator_series(calculate_indicator('OBV', data), 'OBV')
            
            # 计算 CCI
            cci = self._indicator_series(calculate_indicator(
                'CCI', data, timeperiod=self.get_param("cci_period", 14)), 'CCI')
            
            # 计算成交量移动平均线（volume 无 close 列，直接用 rolling）
            volume_ma = data['volume'].rolling(window=self.get_param("volume_ma")).mean()
            
            # 计算波动率 (基于收盘价变化率)
            returns = data['close'].pct_change().rolling(window=self.get_param("volatility_window", 20)).std()
            volatility = returns * np.sqrt(252)  # 年化波动率
            
            return {
                'ma_short': ma_short,
                'ma_mid': ma_mid,
                'ma_long': ma_long,
                'macd': macd,
                'rsi': rsi,
                'boll': boll,
                'atr': atr,
                'volatility': volatility,
                'volume_ma': volume_ma,
                'close': data['close'],
                'volume': data['volume'],
                'obv': obv,
                'cci': cci
            }
        except Exception as e:
            logger.error(f"技术指标计算错误: {str(e)}")
            self._mark_degraded(e)
            return {}

    def _analyze_trend(self, indicators):
        """分析趋势"""
        try:
            # 1. 计算趋势强度
            ma_short = indicators['ma_short']
            ma_mid = indicators['ma_mid']
            ma_long = indicators['ma_long']

            # 确保数据有效性
            if len(ma_short) < 5 or len(ma_mid) < 5 or len(ma_long) < 5:
                self.market_state['trend'] = 'unknown'
                self.market_state['strength'] = None
                return

            # 短期趋势:三序列按索引对齐取共同有效尾部,禁止各dropna后错位比较
            _aligned = pd.concat([ma_short, ma_mid, ma_long], axis=1).dropna().tail(5)
            recent_short = _aligned.iloc[:, 0]
            recent_mid = _aligned.iloc[:, 1]
            recent_long = _aligned.iloc[:, 2]
            
            if len(recent_short) >= 2 and len(recent_mid) >= 2 and len(recent_long) >= 2:
                # 短期趋势
                short_trend = (recent_short.iloc[-1] - recent_short.iloc[0]) / recent_short.iloc[0]
                # 中期趋势
                mid_trend = (recent_mid.iloc[-1] - recent_mid.iloc[0]) / recent_mid.iloc[0]
                # 长期趋势
                long_trend = (recent_long.iloc[-1] - recent_long.iloc[0]) / recent_long.iloc[0]

                # 综合趋势强度
                trend_strength = (short_trend + mid_trend + long_trend) / 3

                # 判断趋势方向
                import math as _m
                threshold = self.get_param("trend_threshold")
                if not _m.isfinite(trend_strength) or not _m.isfinite(threshold) or threshold <= 0:
                    self.market_state['trend'] = 'unknown'
                    self.market_state['strength'] = None
                    return
                if trend_strength > threshold:
                    self.market_state['trend'] = 'up'
                elif trend_strength < -threshold:
                    self.market_state['trend'] = 'down'
                else:
                    self.market_state['trend'] = 'neutral'

                self.market_state['strength'] = abs(trend_strength)
            else:
                self.market_state['trend'] = 'unknown'
                self.market_state['strength'] = None

        except Exception as e:
            logger.error(f"趋势分析错误: {str(e)}")
            self.market_state['trend'] = 'unknown'
            self._mark_degraded(e)
            self.market_state['strength'] = None

    def _analyze_volatility(self, indicators):
        """分析波动率"""
        try:
            volatility = indicators['volatility']
            
            # 获取最新的有效波动率值
            volatility_clean = volatility.dropna()
            if len(volatility_clean) == 0:
                self.market_state['volatility'] = 'unknown'
                return
                
            current_volatility = volatility_clean.iloc[-1]

            import math as _m
            threshold = self.get_param("volatility_threshold")
            if not _m.isfinite(current_volatility) or not _m.isfinite(threshold) or threshold <= 0:
                self.market_state['volatility'] = 'unknown'
                return
            if current_volatility > threshold * 1.5:
                self.market_state['volatility'] = 'high'
            elif current_volatility < threshold * 0.5:
                self.market_state['volatility'] = 'low'
            else:
                self.market_state['volatility'] = 'normal'

        except Exception as e:
            logger.error(f"波动率分析错误: {str(e)}")
            self.market_state['volatility'] = 'unknown'
            self._mark_degraded(e)

    def _analyze_volume(self, indicators):
        """分析成交量"""
        try:
            volume = indicators['volume']
            volume_ma = indicators['volume_ma']
            
            # 按索引对齐:末bar两者都有效才比较,禁止旧量比新均线
            _aligned = pd.concat([volume, volume_ma], axis=1)
            if len(_aligned) == 0 or _aligned.iloc[-1].isna().any():
                self.market_state['volume'] = 'unknown'
                return
            current_volume = _aligned.iloc[-1, 0]
            current_volume_ma = _aligned.iloc[-1, 1]
            import math as _m
            if not _m.isfinite(current_volume) or not _m.isfinite(current_volume_ma):
                self.market_state['volume'] = 'unknown'
                return
            
            if current_volume_ma == 0:
                self.market_state['volume'] = 'unknown'
                return
                
            volume_ratio = current_volume / current_volume_ma

            threshold = self.get_param("volume_threshold")
            if not _m.isfinite(volume_ratio) or not _m.isfinite(threshold) or threshold <= 0:
                self.market_state['volume'] = 'unknown'
                return
            if volume_ratio > threshold:
                self.market_state['volume'] = 'high'
            elif volume_ratio < 1/threshold:
                self.market_state['volume'] = 'low'
            else:
                self.market_state['volume'] = 'normal'

        except Exception as e:
            logger.error(f"成交量分析错误: {str(e)}")
            self.market_state['volume'] = 'unknown'
            self._mark_degraded(e)

    def _analyze_market_regime(self, indicators):
        """分析市场状态"""
        try:
            # 1. 获取各项指标
            rsi_series = self._indicator_series(indicators['rsi'], 'RSI')
            macd_series = indicators['macd']
            boll_series = indicators['boll']
            close_series = indicators['close']

            # 获取最新的有效数据
            rsi_clean = rsi_series.dropna()
            macd_clean = macd_series.dropna() if hasattr(macd_series, 'dropna') else macd_series
            boll_clean = boll_series.dropna() if hasattr(boll_series, 'dropna') else boll_series
            close_clean = close_series.dropna()

            if (len(rsi_clean) == 0 or len(macd_clean) == 0 or
                len(boll_clean) == 0 or len(close_clean) == 0):
                self.market_state['regime'] = 'unknown'
                self._mark_degraded('regime_indicator_empty')
                return

            import math as _m
            # 末bar RSI/close 须有效有限,inf/NaN不落neutral
            if len(rsi_series) == 0 or len(close_series) == 0 \
                    or pd.isna(rsi_series.iloc[-1]) or pd.isna(close_series.iloc[-1]) \
                    or not _m.isfinite(rsi_series.iloc[-1]) or not _m.isfinite(close_series.iloc[-1]):
                self.market_state['regime'] = 'unknown'
                self._mark_degraded('regime_last_bar_invalid')
                return
            current_rsi = rsi_series.iloc[-1]
            current_close = close_series.iloc[-1]

            # 2. 计算市场状态得分 (Z-Score标准化加权评分)
            score = 0.0

            # RSI得分: Z-Score标准化 (历史均值~50, 标准差~15)
            # 正值=看涨倾向, 负值=看跌倾向
            rsi_mean = rsi_clean.mean() if len(rsi_clean) > 0 else 50.0
            rsi_std = rsi_clean.std() if len(rsi_clean) > 0 else 15.0
            if rsi_std > 0:
                rsi_z = (current_rsi - rsi_mean) / rsi_std
            else:
                rsi_z = 0.0
            score += rsi_z * 1.0

            # MACD得分: DIF(MACD列,旧名diff)相较于历史波动标准化。
            # 真实列名 MACD/MACDSignal/MACDHist;列缺失抛错标degraded,
            # 不得 hasattr('diff') 恒真(DataFrame.diff方法)后 KeyError
            # 静默恒unknown(iter209)。
            _macd_col = next((c for c in ('MACD', 'diff')
                              if isinstance(macd_clean, pd.DataFrame)
                              and c in macd_clean.columns), None)
            if _macd_col is not None:
                _macd_s = macd_clean[_macd_col].dropna()
                if len(_macd_s) == 0 or not _m.isfinite(_macd_s.iloc[-1]):
                    raise ValueError('MACD末值缺失/非有限')
                macd_diff = _macd_s.iloc[-1]
                macd_hist_std = _macd_s.std() if len(_macd_s) > 1 else 0.0
                if macd_hist_std and _m.isfinite(macd_hist_std) and macd_hist_std > 0:
                    macd_z = macd_diff / macd_hist_std
                else:
                    macd_z = 0.0
                score += macd_z * 1.2
            elif isinstance(macd_clean, pd.Series):
                macd_val = macd_clean.iloc[-1]
                macd_hist_std = macd_clean.std() if len(macd_clean) > 0 else 0.01
                if macd_hist_std > 0:
                    macd_z = macd_val / macd_hist_std
                else:
                    macd_z = 0.0
                score += macd_z * 1.2
            else:
                raise ValueError(
                    f'MACD列缺失: 实际={list(getattr(macd_clean, "columns", []))}')

            # 布林带得分: 价格在带宽中的位置
            _up_col = next((c for c in ('BBUpper', 'upper')
                            if isinstance(boll_clean, pd.DataFrame)
                            and c in boll_clean.columns), None)
            _lo_col = next((c for c in ('BBLower', 'lower')
                            if isinstance(boll_clean, pd.DataFrame)
                            and c in boll_clean.columns), None)
            _mid_col = next((c for c in ('BBMiddle', 'middle', 'mid')
                             if isinstance(boll_clean, pd.DataFrame)
                             and c in boll_clean.columns), None)
            if _up_col is not None and _lo_col is not None:
                _up_s = boll_clean[_up_col].dropna()
                _lo_s = boll_clean[_lo_col].dropna()
                if len(_up_s) == 0 or len(_lo_s) == 0:
                    raise ValueError('布林带末值缺失')
                upper = _up_s.iloc[-1]
                lower = _lo_s.iloc[-1]
                if not (_m.isfinite(upper) and _m.isfinite(lower)) or upper < lower:
                    raise ValueError('布林带末值非法')
                if _mid_col is not None and len(boll_clean[_mid_col].dropna()):
                    mid = boll_clean[_mid_col].dropna().iloc[-1]
                    if not _m.isfinite(mid):
                        raise ValueError('布林带中轨非有限')
                else:
                    mid = (upper + lower) / 2
                if upper != lower:
                    bb_position = (current_close - mid) / (upper - lower) * 2
                    score += -bb_position * 0.8
            elif isinstance(boll_clean, pd.Series):
                bb_std = boll_clean.std()
                if bb_std > 0:
                    bb_z = (current_close - boll_clean.mean()) / bb_std
                    score += -bb_z * 0.8
            else:
                raise ValueError(
                    f'布林带列缺失: 实际={list(getattr(boll_clean, "columns", []))}')

            # 3. 判断市场状态
            if not _m.isfinite(score):
                self.market_state['regime'] = 'unknown'
                self._mark_degraded('regime_score_nonfinite')
                return
            if score >= 1.5:
                self.market_state['regime'] = 'bull'
            elif score <= -1.5:
                self.market_state['regime'] = 'bear'
            else:
                self.market_state['regime'] = 'neutral'

        except Exception as e:
            logger.error(f"市场状态分析错误: {str(e)}")
            self.market_state['regime'] = 'unknown'
            self._mark_degraded(e)

    def _judge_market_environment(self):
        """综合判断市场环境"""
        try:
            # 1. 获取市场状态
            trend = self.market_state['trend']
            volatility = self.market_state['volatility']
            volume = self.market_state['volume']
            regime = self.market_state['regime']

            # 2. 判断是否适合交易
            if regime == 'bull' and trend == 'up' and volatility == 'normal' and volume == 'normal':
                return True  # 适合做多
            elif regime == 'bear' and trend == 'down' and volatility == 'normal' and volume == 'normal':
                return True  # 适合做空
            elif regime == 'neutral' and volatility == 'low' and volume == 'normal':
                return True  # 适合震荡交易
            else:
                return False  # 不适合交易

        except Exception as e:
            logger.info(f"市场环境判断错误: {str(e)}")
            self._mark_degraded(e)
            return False  # 未知不放行

    def get_market_state(self):
        """获取当前市场状态(深拷贝)"""
        return __import__('copy').deepcopy(self.market_state)

    def is_bull_market(self):
        """判断是否为牛市"""
        return self.market_state['regime'] == 'bull'

    def is_bear_market(self):
        """判断是否为熊市"""
        return self.market_state['regime'] == 'bear'

    def is_high_volatility(self):
        """判断是否为高波动率"""
        return self.market_state['volatility'] == 'high'

    def is_high_volume(self):
        """判断是否为高成交量"""
        return self.market_state['volume'] == 'high'

    def get_trend_strength(self):
        """获取趋势强度"""
        return self.market_state['strength']
