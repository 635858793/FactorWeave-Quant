# -*- coding: utf-8 -*-
"""
特征工程自动化模块
自动生成和选择技术指标特征
"""
from typing import Dict, Any, Optional, List, Tuple
from loguru import logger
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from dataclasses import dataclass
from enum import Enum
import pandas as pd


class FeatureType(Enum):
    MOMENTUM = "momentum"
    TREND = "trend"
    VOLATILITY = "volatility"
    VOLUME = "volume"
    PATTERN = "pattern"
    CUSTOM = "custom"


@dataclass
class FeatureConfig:
    """特征配置"""
    name: str
    type: FeatureType
    enabled: bool = True
    params: Dict[str, Any] = None


class FeatureEngineer:
    """特征工程引擎"""
    
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}
        self.selected_features: List[str] = []
        self.feature_importance: Dict[str, float] = {}
        self.last_selection_error = None
        
        self._momentum_features = [
            'rsi', 'momentum', 'roc', 'stochastic_k', 'stochastic_d',
            'trix', 'cci', 'williams_r', 'mfi'
        ]
        
        self._trend_features = [
            'ma5', 'ma10', 'ma20', 'ma60', 'ma120', 'ma250',
            'ema12', 'ema26', 'ema50', 'macd', 'macd_signal', 'macd_hist',
            'adx', 'plus_di', 'minus_di', 'aroon_up', 'aroon_down', 'aroon_osc'
        ]
        
        self._volatility_features = [
            'atr', 'bb_upper', 'bb_lower', 'bb_width', 'stddev',
            'historical_volatility', 'keltner_upper', 'keltner_lower'
        ]
        
        self._volume_features = [
            'volume_ma5', 'volume_ma20', 'volume_ratio', 'obv', 'vwap',
            'ad', 'mfi_volume', 'cmf'
        ]
    
    def generate_features(
        self, 
        data: pd.DataFrame,
        feature_types: Optional[List[FeatureType]] = None
    ) -> pd.DataFrame:
        """
        自动生成技术指标特征
        
        Args:
            data: 包含 OHLCV 数据的 DataFrame
            feature_types: 要生成的特征类型列表
            
        Returns:
            包含新特征的 DataFrame
        """
        if feature_types is None:
            feature_types = [FeatureType.MOMENTUM, FeatureType.TREND, FeatureType.VOLATILITY, FeatureType.VOLUME]
        
        df = data.copy()
        
        required_cols = ['high', 'low', 'close', 'open', 'volume']
        if not all(col in df.columns for col in required_cols):
            logger.warning(f"数据缺少必要列，需要: {required_cols}")
            return df
        
        for feature_type in feature_types:
            if feature_type == FeatureType.MOMENTUM:
                df = self._add_momentum_features(df)
            elif feature_type == FeatureType.TREND:
                df = self._add_trend_features(df)
            elif feature_type == FeatureType.VOLATILITY:
                df = self._add_volatility_features(df)
            elif feature_type == FeatureType.VOLUME:
                df = self._add_volume_features(df)
        
        df = self._clean_infinite_na(df)
        
        logger.info(f"特征生成完成，共 {len(df.columns)} 个特征")
        return df
    
    def _add_momentum_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """添加动量特征"""
        close = df['close']
        high = df['high']
        low = df['low']
        
        period_rsi = self.config.get('rsi_period', 14)
        df['rsi'] = self._calculate_rsi(close, period_rsi)
        
        df['momentum'] = close.pct_change(periods=10)
        
        df['roc'] = ((close - close.shift(10)) / close.shift(10)) * 100
        
        low_min = low.rolling(window=14).min()
        high_max = high.rolling(window=14).max()
        df['stochastic_k'] = 100 * (close - low_min) / (high_max - low_min)
        df['stochastic_d'] = df['stochastic_k'].rolling(window=3).mean()
        
        period_trix = self.config.get('trix_period', 15)
        ema1 = close.ewm(span=period_trix,adjust=False).mean()
        ema2 = ema1.ewm(span=period_trix,adjust=False).mean()
        ema3 = ema2.ewm(span=period_trix,adjust=False).mean()
        df['trix'] = ((ema3 - ema3.shift(1)) / ema3.shift(1)) * 100
        
        period_cci = self.config.get('cci_period', 20)
        tp = (high + low + close) / 3
        sma_tp = tp.rolling(window=period_cci).mean()
        if len(tp) < period_cci:
            df['cci'] = np.nan
            df['williams_r'] = -100 * (high.rolling(window=14).max() - close) / (high.rolling(window=14).max() - low.rolling(window=14).min()).replace(0,np.nan)
            period_mfi = self.config.get('mfi_period', 14)
            typical_price = (high + low + close) / 3
            money_flow = typical_price * df['volume']
            positive_flow = money_flow.where(typical_price > typical_price.shift(1), 0)
            negative_flow = money_flow.where(typical_price < typical_price.shift(1), 0)
            _ps=positive_flow.rolling(window=period_mfi).sum();_ns=negative_flow.rolling(window=period_mfi).sum();df['mfi']=(100-(100/(1+_ps/_ns.replace(0,np.nan)))).where(_ns!=0,np.where(_ps>0,100.0,50.0)).where(_ps.notna())
            return df
        tp_sw = sliding_window_view(tp.values, period_cci)
        tp_window_means = tp_sw.mean(axis=1)
        mad_values = np.abs(tp_sw - tp_window_means[:, None]).mean(axis=1)
        mad = pd.Series(np.pad(mad_values, (period_cci - 1, 0), constant_values=np.nan), index=tp.index)
        df['cci'] = ((tp - sma_tp) / (0.015 * mad)).where(mad!=0,0.0).where(mad.notna())
        
        df['williams_r'] = -100 * (high.rolling(window=14).max() - close) / (high.rolling(window=14).max() - low.rolling(window=14).min()).replace(0,np.nan)
        
        period_mfi = self.config.get('mfi_period', 14)
        typical_price = (high + low + close) / 3
        money_flow = typical_price * df['volume']
        positive_flow = money_flow.where(typical_price > typical_price.shift(1), 0)
        negative_flow = money_flow.where(typical_price < typical_price.shift(1), 0)
        positive_sum = positive_flow.rolling(window=period_mfi).sum()
        negative_sum = negative_flow.rolling(window=period_mfi).sum()
        mfi = (100 - (100 / (1 + positive_sum / negative_sum.replace(0,np.nan)))).where(negative_sum!=0,np.where(positive_sum>0,100.0,50.0)).where(positive_sum.notna())
        df['mfi'] = mfi
        
        return df
    
    def _add_trend_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """添加趋势特征"""
        close = df['close']
        
        for period in [5, 10, 20, 60, 120, 250]:
            df[f'ma{period}'] = close.rolling(window=period).mean()
        
        for period in [12, 26, 50]:
            df[f'ema{period}'] = close.ewm(span=period, adjust=False).mean()
        
        from core.indicators.indicators_algorithm import calc_macd
        df['macd'],df['macd_signal'],df['macd_hist']=calc_macd(close.astype(float),12,26,9)
        
        period_adx = self.config.get('adx_period', 14)
        high = df['high']
        low = df['low']
        
        up=high.diff(); down=-low.diff()
        plus_dm=up.where((up>down)&(up>0),0.0); minus_dm=down.where((down>up)&(down>0),0.0)
        
        tr1 = high - low
        tr2 = abs(high - close.shift(1))
        tr3 = abs(low - close.shift(1))
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        
        _w=lambda x:x.ewm(alpha=1.0/period_adx,adjust=False,min_periods=period_adx).mean()
        atr=_w(tr); plus_di=100*_w(plus_dm)/atr.replace(0,np.nan); minus_di=100*_w(minus_dm)/atr.replace(0,np.nan)
        dx=(100*abs(plus_di-minus_di)/(plus_di+minus_di).replace(0,np.nan))
        df['adx']=dx.ewm(alpha=1.0/period_adx,adjust=False,min_periods=period_adx).mean()
        df['plus_di'] = plus_di
        df['minus_di'] = minus_di
        
        period_aroon = 25
        if len(high) < period_aroon + 1:
            df['aroon_up'] = np.nan
            df['aroon_down'] = np.nan
            df['aroon_osc'] = np.nan
            return df
        aroon_sw_high = sliding_window_view(high.values, period_aroon + 1)
        df['aroon_up'] = pd.Series(np.pad(np.argmax(aroon_sw_high, axis=1).astype(float) / period_aroon * 100, (period_aroon, 0), constant_values=np.nan), index=high.index)
        aroon_sw_low = sliding_window_view(low.values, period_aroon + 1)
        df['aroon_down'] = pd.Series(np.pad(np.argmin(aroon_sw_low, axis=1).astype(float) / period_aroon * 100, (period_aroon, 0), constant_values=np.nan), index=low.index)
        df['aroon_osc'] = df['aroon_up'] - df['aroon_down']
        
        return df
    
    def _add_volatility_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """添加波动率特征"""
        close = df['close']
        high = df['high']
        low = df['low']
        
        period_atr = self.config.get('atr_period', 14)
        tr1 = high - low
        tr2 = abs(high - close.shift(1))
        tr3 = abs(low - close.shift(1))
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        df['atr'] = tr.ewm(alpha=1.0/period_atr,adjust=False,min_periods=period_atr).mean()
        
        period_bb = 20
        bb_std = close.rolling(window=period_bb).std(ddof=0)
        bb_ma = close.rolling(window=period_bb).mean()
        df['bb_upper'] = bb_ma + 2 * bb_std
        df['bb_lower'] = bb_ma - 2 * bb_std
        df['bb_width'] = (df['bb_upper'] - df['bb_lower']) / bb_ma
        
        df['stddev'] = close.rolling(window=20).std()
        
        df['historical_volatility'] = close.pct_change().rolling(window=20).std() * np.sqrt(252)
        
        period_kc = 20
        kc_ma = close.rolling(window=period_kc).mean()
        kc_atr = df['atr']
        df['keltner_upper'] = kc_ma + 2 * kc_atr
        df['keltner_lower'] = kc_ma - 2 * kc_atr
        
        return df
    
    def _add_volume_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """添加成交量特征"""
        close = df['close']
        volume = df['volume']
        high = df['high']
        low = df['low']
        
        df['volume_ma5'] = volume.rolling(window=5).mean()
        df['volume_ma20'] = volume.rolling(window=20).mean()
        df['volume_ratio'] = volume / df['volume_ma20']
        
        df['obv'] = (np.sign(close.diff()) * volume).fillna(0).cumsum()
        
        typical_price = (high + low + close) / 3
        # Rolling-window VWAP (default 20 bars, config 'vwap_window'):
        # full-history cumsum anchored at the first bar makes the feature
        # depend on sample start / stale prices and never forgets; a
        # session-anchored VWAP would need intraday bars reset per day,
        # which daily-bar features do not have. min_periods=1 keeps the
        # warmup causal (expanding within the window) instead of NaN->0.
        _vwap_window = int(self.config.get('vwap_window', 20))
        df['vwap'] = ((typical_price * volume).rolling(window=_vwap_window, min_periods=1).sum()
                      / volume.rolling(window=_vwap_window, min_periods=1).sum())
        
        _rng=(high-low).replace(0,np.nan)
        clv=(((close-low)-(high-close))/_rng).fillna(0.0)
        df['ad']=(clv*volume).cumsum()  # Chaikin A/D, 旧版是资金流差分累积
        
        # mfi_volume: 与动量组 mfi 同口径（此前只在特征清单里、从未生成）
        if 'mfi' in df.columns:
            df['mfi_volume'] = df['mfi']
        else:
            period_mfi = self.config.get('mfi_period', 14)
            mf = typical_price * volume
            pos = mf.where(typical_price > typical_price.shift(1), 0)
            neg = mf.where(typical_price < typical_price.shift(1), 0)
            _ps=pos.rolling(window=period_mfi).sum();_ns=neg.rolling(window=period_mfi).sum();df['mfi_volume']=(100-(100/(1+_ps/_ns.replace(0,np.nan)))).where(_ns!=0,np.where(_ps>0,100.0,50.0)).where(_ps.notna())

        period_cmf = 20
        df['cmf'] = (clv*volume).rolling(window=period_cmf).sum()/volume.rolling(window=period_cmf).sum().replace(0,np.nan)
        
        return df
    
    def _calculate_rsi(self, series: pd.Series, period: int = 14) -> pd.Series:
        """RSI via single Wilder source (flat -> 50, was 0 via epsilon)."""
        from core.indicators.indicators_algorithm import calc_rsi
        return calc_rsi(series.astype('float64'), n=period)

    def _clean_infinite_na(self, df: pd.DataFrame) -> pd.DataFrame:
        """清理无穷值和NA"""
        return df.replace([np.inf, -np.inf], np.nan)  # 不 ffill/fillna 伪造预热期
    

    def extract_training_features(self, df: pd.DataFrame, horizon: int = 0) -> pd.DataFrame:
        """训练用通用特征（统一入口，替代 model_training_service 内嵌实现）。

        全部为因果特征：t 行只依赖 <=t 的数据（截断验证见
        tests/test_deadcode_revival.py）。列名/口径与原内嵌实现一致，
        horizon>0 时截去尾部 horizon+1 行以对齐未来收益标签
        （入场 t+1、出场 t+horizon+1，少截 1 行会留无出场价的样本）。
        """
        close = df['close'].astype(float)
        volume = df['volume'].astype(float).replace(0, np.nan)
        high = df['high'].astype(float)
        low = df['low'].astype(float)
        open_price = df['open'].astype(float)

        # Warmup rows stay NaN and are dropped below: fillna(0/1)
        # fabricated training samples (return=0, vol=0, ratio=1) for
        # bars where the indicator does not exist yet.
        feature_frame = pd.DataFrame(index=df.index)
        feature_frame['return_1'] = close.pct_change()
        feature_frame['return_5'] = close.pct_change(5)
        feature_frame['momentum_10'] = close.pct_change(10)
        # price_change as RELATIVE change: raw diff() scale depends on
        # price level (a 100-yuan stock dwarfs a 5-yuan one).
        feature_frame['price_change'] = close.pct_change()
        feature_frame['high_low_spread'] = (high - low) / close.replace(0, np.nan)
        feature_frame['close_open_ratio'] = (close - open_price) / open_price.replace(0, np.nan)
        feature_frame['volatility_5'] = close.pct_change().rolling(5).std()
        feature_frame['volatility_20'] = close.pct_change().rolling(20).std()
        feature_frame['sma_ratio_5_20'] = close.rolling(5).mean() / (close.rolling(20).mean() + 1e-9)
        feature_frame['ema_ratio_12_26'] = close.ewm(span=12).mean() / (close.ewm(span=26).mean() + 1e-9)
        feature_frame['volume_zscore'] = ((volume - volume.rolling(20).mean()) /
                                          (volume.rolling(20).std() + 1e-9))
        feature_frame['volume_acceleration'] = volume.pct_change()
        feature_frame['bollinger_width'] = (close.rolling(20).std() * 2) / close.replace(0, np.nan)
        true_ranges = pd.concat([
            (high - low).abs(),
            (high - close.shift(1)).abs(),
            (low - close.shift(1)).abs()
        ], axis=1)
        # ATR relative to price (scale-free), warmup NaN dropped below
        feature_frame['avg_true_range'] = true_ranges.max(axis=1) / close.replace(0, np.nan)

        if horizon > 0:
            feature_frame = feature_frame.iloc[:-(horizon + 1)]

        feature_frame = feature_frame.replace([np.inf, -np.inf], np.nan)
        # Drop warmup/invalid rows instead of fabricating values;
        # index alignment with labels is by index in the caller.
        return feature_frame.dropna()

    def latest_feature_dict(self, price_data: pd.DataFrame) -> Dict[str, float]:
        """最新一根 K 线的特征字典（统一入口，替代 training_data_collector 内嵌实现）。

        只用传入数据本身（调用方负责截断到信号时点，禁止传入未来数据）。
        键名/口径与原内嵌实现一致。
        """
        features: Dict[str, float] = {}
        _missing = []
        if price_data is None or len(price_data) == 0 or 'close' not in price_data.columns:
            self.last_missing_features = ['all']
            return features
        close = price_data['close'].astype(float)
        current_price = float(close.iloc[-1])
        for window in (5, 10, 20, 60):
            sma = close.rolling(window=window).mean()
            last = float(sma.iloc[-1]) if len(sma) else float('nan')
            features[f'price_sma{window}_ratio'] = current_price / last if last == last and last != 0 else float('nan')
            if not (last == last and last != 0): _missing.append(f'price_sma{window}_ratio')
        rsi = self._calculate_rsi(close, 14)
        if len(rsi) and rsi.iloc[-1] == rsi.iloc[-1]:
            features['rsi_14'] = float(rsi.iloc[-1])
        if len(close) >= 26:
            macd_line = close.ewm(span=12).mean() - close.ewm(span=26).mean()
            signal_line = macd_line.ewm(span=9).mean()
            features['macd_signal'] = 1.0 if macd_line.iloc[-1] > signal_line.iloc[-1] else 0.0
        else:
            features['macd_signal'] = float('nan'); _missing.append('macd_signal')
        for window in (5, 10, 20):
            mom = close.pct_change(window)
            features[f'momentum_{window}d'] = float(mom.iloc[-1]) if len(mom) and mom.iloc[-1] == mom.iloc[-1] else float('nan')
            if not (len(mom) and mom.iloc[-1] == mom.iloc[-1]): _missing.append(f'momentum_{window}d')
        returns = close.pct_change().dropna()
        for window in (20, 60):
            vol = returns.tail(window).std() * np.sqrt(252)
            features[f'volatility_{window}d'] = float(vol) if vol == vol else float('nan')
            if vol != vol: _missing.append(f'volatility_{window}d')
        if 'volume' in price_data.columns:
            volume_sma_20 = price_data['volume'].astype(float).rolling(window=20).mean()
            last = float(volume_sma_20.iloc[-1]) if len(volume_sma_20) else float('nan')
            current_volume = float(price_data['volume'].iloc[-1])
            features['volume_ratio'] = current_volume / last if last == last and last != 0 else float('nan')
            if not (last == last and last != 0): _missing.append('volume_ratio')
        if len(price_data) < 20:
            features['price_position'] = float('nan'); _missing.append('price_position')
        if len(price_data) >= 20:
            recent_high = float(close.tail(20).max())
            recent_low = float(close.tail(20).min())
            features['price_position'] = (current_price - recent_low) / (recent_high - recent_low) if recent_high > recent_low else float('nan')
            if not recent_high > recent_low: _missing.append('price_position')
        self.last_missing_features = _missing
        self.last_feature_degraded = bool(_missing)
        return features

    def select_features(
        self,
        X: pd.DataFrame,
        y: pd.Series,
        method: str = "importance",
        n_features: int = 50
    ) -> List[str]:
        """
        特征选择（警告：只能在训练集上调用！在全样本上选特征再在
        测试集评估 = 选择泄漏，分数系统性乐观。本函数无法知道调用方
        是否传入了全样本，调用方必须只传训练段。）
        
        Args:
            X: 特征数据
            y: 目标变量
            method: 选择方法 ('importance', 'correlation', 'mutual_info')
            n_features: 选择特征数量
            
        Returns:
            选中的特征列表
        """
        if X is None or y is None or len(X) != len(y) or not X.index.equals(y.index):
            self.selected_features=[]; self.last_selection_error='xy_index_mismatch'
            raise ValueError("X/y索引不一致,拒绝错位标签选特征")
        if X.columns.duplicated().any():
            self.selected_features=[]; self.last_selection_error='duplicate_columns'
            raise ValueError("X列名重复,拒绝选特征")
        if isinstance(n_features,bool) or not isinstance(n_features,int) or n_features<=0:
            self.selected_features=[]; self.last_selection_error=f'invalid_n_features:{n_features!r}'
            raise ValueError(f"n_features须为正整数: {n_features!r}")
        if method == "importance":
            selected = self._select_by_importance(X, y, n_features)
        elif method == "correlation":
            selected = self._select_by_correlation(X, y, n_features)
        elif method == "mutual_info":
            selected = self._select_by_mutual_info(X, y, n_features)
        else:
            # 未知方法不得以全特征冒充选择成功
            self.selected_features = []
            self.last_selection_error = f'unknown_method:{method}'
            raise ValueError(f"未知特征选择方法: {method}")
        # n_features>列数/选中不足:保留交付但披露partial,不静默冒充选满
        if len(selected) < n_features:
            self.last_selection_error = (
                f'partial_selection:requested={n_features},'
                f'selected={len(selected)},available={len(X.columns)}')
            logger.warning(f"特征选择未选满: {self.last_selection_error}")
        else:
            self.last_selection_error = None

        self.selected_features = selected
        logger.info(f"特征选择完成，选中 {len(selected)} 个特征")
        return selected
    
    def _select_by_importance(self, X: pd.DataFrame, y: pd.Series, n: int) -> List[str]:
        """基于特征重要性选择"""
        from sklearn.ensemble import RandomForestClassifier
        
        try:
            rf = RandomForestClassifier(n_estimators=100, random_state=42, n_jobs=-1)
            self.last_fillna_cells = int(X.isna().sum().sum())
            rf.fit(X.fillna(0), y)
            
            importances = pd.Series(rf.feature_importances_, index=X.columns)
            importances = importances.sort_values(ascending=False)
            
            self.feature_importance = importances.to_dict()
            
            return list(importances.head(n).index)
        except Exception as e:
            # 失败不得以前n列冒充重要性选中
            self.selected_features = []; self.feature_importance = {}
            self.last_selection_error = str(e)
            raise RuntimeError(f"特征重要性计算失败: {e}") from e
    
    def _select_by_correlation(self, X: pd.DataFrame, y: pd.Series, n: int) -> List[str]:
        """基于与目标相关性选择"""
        correlations = X.corrwith(y).abs()
        correlations = correlations[np.isfinite(correlations)].sort_values(ascending=False)
        if correlations.empty:
            self.selected_features = []; self.feature_importance = {}
            self.last_selection_error = 'no_finite_correlation'
            raise RuntimeError("特征相关性无有限值,拒绝冒充选中")
        self.feature_importance = correlations.to_dict()
        return list(correlations.head(n).index)
    
    def _select_by_mutual_info(self, X: pd.DataFrame, y: pd.Series, n: int) -> List[str]:
        """基于互信息选择"""
        from sklearn.feature_selection import mutual_info_classif
        
        try:
            self.last_fillna_cells = int(X.isna().sum().sum())
            mi_scores = mutual_info_classif(X.fillna(0), y, random_state=42)
            mi_series = pd.Series(mi_scores, index=X.columns).sort_values(ascending=False)
            self.feature_importance = mi_series.to_dict()
            return list(mi_series.head(n).index)
        except Exception as e:
            self.selected_features = []; self.feature_importance = {}
            self.last_selection_error = str(e)
            raise RuntimeError(f"互信息计算失败: {e}") from e
    
    def get_feature_names(self, feature_types: Optional[List[FeatureType]] = None) -> List[str]:
        """获取所有可用特征名"""
        if feature_types is None:
            feature_types = [FeatureType.MOMENTUM, FeatureType.TREND, FeatureType.VOLATILITY, FeatureType.VOLUME]
        
        all_features = []
        for ft in feature_types:
            if ft == FeatureType.MOMENTUM:
                all_features.extend(self._momentum_features)
            elif ft == FeatureType.TREND:
                all_features.extend(self._trend_features)
            elif ft == FeatureType.VOLATILITY:
                all_features.extend(self._volatility_features)
            elif ft == FeatureType.VOLUME:
                all_features.extend(self._volume_features)
        
        return all_features


def create_feature_engineer(config: Optional[Dict[str, Any]] = None) -> FeatureEngineer:
    """创建特征工程引擎工厂函数"""
    return FeatureEngineer(config)
