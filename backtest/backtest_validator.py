from loguru import logger
"""
专业级回测数据验证器模块
确保回测数据质量和参数合理性，对标行业专业软件标准
"""

import pandas as pd
import numpy as np
from typing import Dict, List, Optional, Any, Tuple, Union
from datetime import datetime, timedelta
from enum import Enum
from dataclasses import dataclass
import warnings
# 纯Loguru架构，移除旧的日志导入

class BacktestValidationLevel(Enum):
    """回测验证级别枚举"""
    BASIC = "basic"              # 基础验证
    STANDARD = "standard"        # 标准验证
    STRICT = "strict"            # 严格验证
    PROFESSIONAL = "professional"  # 专业级验证

class BacktestDataQuality(Enum):
    """回测数据质量等级"""
    EXCELLENT = "excellent"      # 优秀 (95-100%)
    GOOD = "good"               # 良好 (85-94%)
    FAIR = "fair"               # 一般 (70-84%)
    POOR = "poor"               # 较差 (<70%)

@dataclass
class BacktestValidationResult:
    """回测验证结果数据类"""
    is_valid: bool
    quality_score: float  # 0-100分
    quality_level: BacktestDataQuality
    errors: List[str]
    warnings: List[str]
    suggestions: List[str]
    metrics: Dict[str, Any]
    validation_time: datetime

    def __post_init__(self):
        # iter214:归一校验+深拷贝——is_valid='false' 真值、NaN 分数、
        # EXCELLENT 与低分/errors 并存不得成立。
        import copy as _copy_bvr
        import math as _math_bvr
        from core.bool_parsing import strict_bool as _sb_bvr, \
            is_valid_bool_value as _ivb_bvr
        if not _ivb_bvr(self.is_valid):
            raise ValueError(
                f"BacktestValidationResult.is_valid须合法bool: {self.is_valid!r}")
        self.is_valid = _sb_bvr(self.is_valid)
        if isinstance(self.quality_score, bool) or not isinstance(
                self.quality_score, (int, float)) or not _math_bvr.isfinite(
                float(self.quality_score)) or not (
                0 <= float(self.quality_score) <= 100):
            raise ValueError(
                f"quality_score须有限[0,100]: {self.quality_score!r}")
        self.quality_score = float(self.quality_score)
        if isinstance(self.quality_level, str):
            _lvl_raw = self.quality_level.strip().lower()
            try:
                self.quality_level = BacktestDataQuality(_lvl_raw)
            except ValueError:
                try:
                    self.quality_level = BacktestDataQuality[_lvl_raw.upper()]
                except KeyError:
                    raise ValueError(
                        f"quality_level未知: {self.quality_level!r}") from None
        if not isinstance(self.quality_level, BacktestDataQuality):
            raise ValueError("quality_level须BacktestDataQuality枚举")
        _expect_level = (
            BacktestDataQuality.EXCELLENT if self.quality_score >= 95 else
            BacktestDataQuality.GOOD if self.quality_score >= 85 else
            BacktestDataQuality.FAIR if self.quality_score >= 70 else
            BacktestDataQuality.POOR)
        if self.quality_level is not _expect_level:
            raise ValueError(
                f"quality_level与quality_score不一致: "
                f"{self.quality_level.value} vs {self.quality_score}分"
                f"(应{_expect_level.value})")
        for _f in ('errors', 'warnings', 'suggestions'):
            _v = getattr(self, _f)
            if _v is None:
                _v = []
            if isinstance(_v, (str, bytes)) or not isinstance(_v, (list, tuple)):
                raise ValueError(f"{_f}须字符串列表")
            if any(not isinstance(_x, str) for _x in _v):
                raise ValueError(f"{_f}须字符串列表")
            setattr(self, _f, list(_v))
        if self.metrics is None:
            self.metrics = {}
        if not isinstance(self.metrics, dict):
            raise ValueError("metrics须dict")
        self.metrics = _copy_bvr.deepcopy(self.metrics)
        from core.strict_json import reject_nonfinite_values as _rnf_bvr
        _rnf_bvr(self.metrics)
        if isinstance(self.validation_time, str):
            try:
                self.validation_time = datetime.fromisoformat(
                    self.validation_time.strip().replace('Z', '+00:00'))
            except Exception:
                raise ValueError(
                    f"validation_time不可解析: {self.validation_time!r}") from None
        if not isinstance(self.validation_time, datetime):
            raise ValueError("validation_time须datetime")
        _now_bvr = datetime.now(self.validation_time.tzinfo) \
            if getattr(self.validation_time, 'tzinfo', None) else datetime.now()
        if (self.validation_time - _now_bvr).total_seconds() > 300:
            raise ValueError("validation_time未来拒绝")
        # is_valid=True 与 errors 并存冲突,fail-closed 降级不假有效
        if self.is_valid and self.errors:
            self.is_valid = False

class ProfessionalBacktestValidator:
    """
    专业级回测验证器
    对标行业专业软件标准，提供全面的回测质量控制
    """

    def __init__(self,
                 validation_level: BacktestValidationLevel = BacktestValidationLevel.PROFESSIONAL):
        """
        初始化专业级回测验证器

        Args:
            # log_manager: 已迁移到Loguru日志系统
            validation_level: 验证级别
        """
        # 纯Loguru架构，移除log_manager依赖
        if isinstance(validation_level,str):
            try: validation_level=BacktestValidationLevel(validation_level.lower())
            except Exception: raise ValueError(f'validation_level无效:{validation_level!r}')
        if not isinstance(validation_level,BacktestValidationLevel): raise ValueError('validation_level须枚举')
        self.validation_level = validation_level
        self.validation_rules = self._initialize_validation_rules()
        _lvl={BacktestValidationLevel.BASIC:(20,0.2,1),BacktestValidationLevel.STANDARD:(60,0.1,5),BacktestValidationLevel.STRICT:(126,0.05,10),BacktestValidationLevel.PROFESSIONAL:(252,0.05,10)}[validation_level]
        self.validation_rules['data_requirements']['min_records']=_lvl[0]
        self.validation_rules['data_requirements']['max_missing_ratio']=_lvl[1]
        self.validation_rules['performance_requirements']['min_trades']=_lvl[2]

    # iter217 统一未来门:时间戳超过当前时间+5分钟时钟偏差即未来;
    # 日线日期语义下日期(午夜戳)>今日亦未来(哪怕距午夜不足5分钟)。
    # 历史回测时间戳都在过去,不误杀;今日日线(今日午夜)合法。
    _FUTURE_TOLERANCE = pd.Timedelta(minutes=5)

    @classmethod
    def _future_mask(cls, idx) -> "np.ndarray":
        _idx = pd.DatetimeIndex(idx)
        _now = pd.Timestamp.now(tz=_idx.tz) if _idx.tz is not None \
            else pd.Timestamp.now()
        return np.asarray(
            (_idx > _now + cls._FUTURE_TOLERANCE)
            | ((_idx == _idx.normalize())
               & (_idx.normalize() > _now.normalize())))

    @staticmethod
    def _identity_strict_equal(a, b) -> bool:
        """身份全等(iter223):两值逐值合法且代码相同;裸码按
        代码段推断市场后与带后缀全等(000001≡000001.SZ,
        000001≢000001.SH——后者本身非法);非A股裸码与带
        后缀不桥接。symbols_match 的裸码通配不得洗白错市场。"""
        from core.symbol_identity import (
            is_valid_identity_value as _iiv_eq,
            parse_symbol as _ps_eq,
            a_share_market_code as _amc_eq)
        if not _iiv_eq(a) or not _iiv_eq(b):
            return False
        _ma, _ca = _ps_eq(a)
        _mb, _cb = _ps_eq(b)
        if _ca != _cb:
            return False
        if _ma is None and len(_ca) == 6 and _ca.isdigit():
            _ma = _amc_eq(a)[0]
        if _mb is None and len(_cb) == 6 and _cb.isdigit():
            _mb = _amc_eq(b)[0]
        return _ma == _mb

    @classmethod
    def _is_future_ts(cls, ts) -> bool:
        _ts = pd.Timestamp(ts)
        if pd.isna(_ts):
            return False
        _now = pd.Timestamp.now(tz=_ts.tzinfo) if _ts.tzinfo is not None \
            else pd.Timestamp.now()
        return bool(_ts > _now + cls._FUTURE_TOLERANCE
                    or (_ts == _ts.normalize()
                        and _ts.normalize() > _now.normalize()))

    def _initialize_validation_rules(self) -> Dict[str, Dict]:
        """初始化验证规则"""
        return {
            "data_requirements": {
                "required_columns": ["open", "high", "low", "close", "volume"],
                "optional_columns": ["amount", "datetime", "date"],
                "min_records": 252,  # 至少一年数据
                "max_missing_ratio": 0.05,  # 最大缺失比例5%
                "price_consistency_tolerance": 0.001,  # 价格一致性容忍度
            },
            "signal_requirements": {
                "valid_signal_values": [-1, 0, 1],  # 有效信号值
                "min_signal_frequency": 0.01,  # 最小信号频率1%
                "max_signal_frequency": 0.5,   # 最大信号频率50%
                "signal_change_tolerance": 0.8,  # 信号变化容忍度
            },
            "parameter_requirements": {
                "initial_capital": {"min": 10000, "max": 100000000},
                "position_size": {"min": 0.01, "max": 1.0},
                "commission_pct": {"min": 0.0001, "max": 0.01},
                "slippage_pct": {"min": 0.0001, "max": 0.01},
                "stop_loss_pct": {"min": 0.01, "max": 0.5},
                "take_profit_pct": {"min": 0.01, "max": 1.0},
            },
            "performance_requirements": {
                "min_trades": 10,  # 最少交易次数
                "max_drawdown_threshold": 0.5,  # 最大回撤阈值50%
                "min_sharpe_threshold": -2.0,   # 最小夏普比率阈值
                "max_volatility_threshold": 1.0,  # 最大波动率阈值100%
            }
        }

    def validate_backtest_data(self, data: pd.DataFrame, signal_col: str = 'signal',
                               stock_code: str = None) -> BacktestValidationResult:
        """
        验证回测数据

        Args:
            data: 回测数据DataFrame
            signal_col: 信号列名
            stock_code: 股票代码

        Returns:
            BacktestValidationResult: 验证结果
        """
        start_time = datetime.now()
        errors = []
        warnings = []
        suggestions = []
        metrics = {}

        try:
            # stock_code 参数逐值严检(iter223):000001.SH/
            # 600000.XX/UNKNOWN 本身非法,不得靠裸码通配判valid
            _stock_code_given = stock_code is not None and not (
                isinstance(stock_code, str) and not stock_code.strip())
            if _stock_code_given:
                from core.symbol_identity import (
                    is_valid_identity_value as _iiv_sc)
                if not _iiv_sc(stock_code):
                    errors.append(
                        f'stock_code身份非法(错市场/垃圾后缀/占位词): {stock_code!r}')
            _identities={}
            for _idc in ('code','symbol','stock_code','ts_code'):
                if hasattr(data,'columns') and _idc in data.columns:
                    if data[_idc].isna().any() or any(not str(v).strip() for v in data[_idc].dropna()):
                        errors.append(f'身份列{_idc}含空行,身份未评估')
                    _raw_vals=list(data[_idc].dropna().unique())
                    from core.symbol_identity import is_valid_identity_value as _iiv_bv
                    if any(not _iiv_bv(v) for v in _raw_vals):
                        errors.append(f'身份列{_idc}含无效身份(bool/数值/占位词拒绝): {_raw_vals[:3]!r}')
                    _vals=[str(v).strip() for v in _raw_vals if str(v).strip()]
                    if len(_vals)>1: errors.append(f'多标的panel身份列{_idc}多值,单标的验证拒绝')
                    elif _vals:
                        _identities[_idc]=_vals[0]
                        # 裸码推断市场全等:错市场计error(iter223)
                        if _stock_code_given and not self._identity_strict_equal(_vals[0], stock_code): errors.append(f'身份列{_idc}={_vals[0]}与stock_code={stock_code}不符')
                    elif len(data)>0:
                        errors.append(f'身份列{_idc}全空,身份未评估')
            from core.symbol_identity import identity_conflict as _ic
            if _identities and _ic(list(_identities.values())):
                errors.append(f'身份列互相冲突: {_identities}')
            if _stock_code_given and not _identities:
                # 传了stock_code但数据无身份列:身份未评估,不得判valid
                errors.append(f'无身份列,stock_code={stock_code}身份未评估')
            # 1. 数据结构验证
            structure_score = self._validate_data_structure(
                data, errors, warnings)
            metrics["structure_score"] = structure_score

            # 2. 数据质量验证
            quality_score = self._validate_data_quality(data, errors, warnings)
            metrics["quality_score"] = quality_score

            # 3. 信号验证
            signal_score = self._validate_signals(
                data, signal_col, errors, warnings)
            metrics["signal_score"] = signal_score

            # 4. 时间序列验证
            timeseries_score = self._validate_timeseries(
                data, errors, warnings)
            metrics["timeseries_score"] = timeseries_score

            # 5. 市场数据合理性验证
            market_score = self._validate_market_data(
                data, stock_code, errors, warnings)
            metrics["market_score"] = market_score

            # 计算总体质量分数
            _subs=[structure_score, quality_score, signal_score, timeseries_score, market_score]
            metrics['data_quality_subscore']=quality_score
            quality_score = float(np.mean(_subs))
            if errors or min(_subs) <= 0 or any('数据长度不足' in _w for _w in warnings):
                quality_score = min(quality_score, 40.0)  # 硬错误/短数据不被均值稀释成FAIR

            # 确定质量等级
            quality_level = self._determine_quality_level(quality_score)

            # 生成改进建议
            suggestions = self._generate_suggestions(metrics, errors, warnings)

            # 记录验证结果
            logger.info(
                f"回测数据验证完成 - 股票: {stock_code}, 质量分数: {quality_score:.2f}, "
                f"等级: {quality_level.value}, 错误: {len(errors)}, 警告: {len(warnings)}"
            )

            return BacktestValidationResult(
                is_valid=len(errors) == 0,
                quality_score=quality_score,
                quality_level=quality_level,
                errors=errors,
                warnings=warnings,
                suggestions=suggestions,
                metrics=metrics,
                validation_time=start_time
            )

        except Exception as e:
            logger.error(f"回测数据验证异常: {str(e)}")
            return BacktestValidationResult(
                is_valid=False,
                quality_score=0.0,
                quality_level=BacktestDataQuality.POOR,
                errors=[f"验证过程异常: {str(e)}"],
                warnings=[],
                suggestions=["请检查数据格式和完整性"],
                metrics={},
                validation_time=start_time
            )

    def validate_backtest_parameters(self, params: Dict[str, Any]) -> BacktestValidationResult:
        """
        验证回测参数

        Args:
            params: 回测参数字典

        Returns:
            BacktestValidationResult: 验证结果
        """
        start_time = datetime.now()
        errors = []
        warnings = []
        suggestions = []
        metrics = {}

        try:
            rules = self.validation_rules["parameter_requirements"]
            if not params:
                errors.append("回测参数为空,未评估不得满分")
            for _req in rules:
                if _req not in params:
                    errors.append(f"缺少必需参数: {_req}")  # 缺5项不得is_valid冒充已评估
            for _k, _v in params.items():
                if _k not in rules: errors.append(f"未知参数: {_k}")
                if isinstance(_v,bool) or not isinstance(_v,(int,float)): errors.append(f"参数 {_k} 须数值")
                elif not np.isfinite(_v): errors.append(f"参数 {_k} 非有限值")
            # 验证各个参数
            for param_name, param_value in params.items():
                if param_name in rules:
                    param_rules = rules[param_name]

                    # 检查范围
                    if "min" in param_rules and param_value < param_rules["min"]:
                        errors.append(
                            f"参数 {param_name} 值 {param_value} 小于最小值 {param_rules['min']}")

                    if "max" in param_rules and param_value > param_rules["max"]:
                        errors.append(
                            f"参数 {param_name} 值 {param_value} 大于最大值 {param_rules['max']}")

            # 参数组合合理性检查
            if "stop_loss_pct" in params and "take_profit_pct" in params:
                if params["stop_loss_pct"] >= params["take_profit_pct"]:
                    warnings.append("止损比例不应大于等于止盈比例")

            if "commission_pct" in params and "slippage_pct" in params:
                total_cost = params["commission_pct"] + params["slippage_pct"]
                if total_cost > 0.02:  # 总成本超过2%
                    warnings.append(f"总交易成本过高: {total_cost:.3%}")

            _missing_opt = [k for k in rules if k not in params]
            # 计算参数合理性得分:未评估项不冒充满分
            param_score = 100.0 - len(errors) * 20 - len(warnings) * 5 - len(_missing_opt) * 5
            param_score = max(0, param_score)

            quality_level = self._determine_quality_level(param_score)

            return BacktestValidationResult(
                is_valid=len(errors) == 0,
                quality_score=param_score,
                quality_level=quality_level,
                errors=errors,
                warnings=warnings,
                suggestions=suggestions,
                metrics={"parameter_score": param_score},
                validation_time=start_time
            )

        except Exception as e:
            logger.error(f"回测参数验证异常: {str(e)}")
            return BacktestValidationResult(
                is_valid=False,
                quality_score=0.0,
                quality_level=BacktestDataQuality.POOR,
                errors=[f"验证过程异常: {str(e)}"],
                warnings=[],
                suggestions=["请检查参数格式和类型"],
                metrics={},
                validation_time=start_time
            )

    def _validate_data_structure(self, data: pd.DataFrame,
                                 errors: List[str], warnings: List[str]) -> float:
        """验证数据结构"""
        if data is None or data.empty:
            errors.append("数据为空")
            return 0.0

        rules = self.validation_rules["data_requirements"]
        required_columns = rules["required_columns"]

        # 检查必需列
        missing_columns = [
            col for col in required_columns if col not in data.columns]
        if missing_columns:
            errors.append(f"缺少必需列: {missing_columns}")
            return 0.0

        # 检查数据长度
        min_records = rules["min_records"]
        if len(data) < min_records:
            _msg=f"数据长度不足未评估，至少 {min_records} 条，当前 {len(data)} 条"
            if self.validation_level in (BacktestValidationLevel.STRICT,BacktestValidationLevel.PROFESSIONAL): errors.append(_msg)
            else: warnings.append(_msg)
            score=min(score,50.0) if 'score' in locals() else 50.0

        score = locals().get('score',100.0)
        for col in required_columns:
            if col in data.columns:
                if not pd.api.types.is_numeric_dtype(data[col]):
                    warnings.append(f"列 {col} 应为数值类型")
                    score -= 10

        return max(0, score)

    def _validate_data_quality(self, data: pd.DataFrame,
                               errors: List[str], warnings: List[str]) -> float:
        """验证数据质量"""
        if data.empty:
            return 0.0

        rules = self.validation_rules["data_requirements"]
        score = 100.0

        # 检查缺失值:必需列逐列算,无关列不得稀释必需列缺失
        _req = [c for c in ["open","high","low","close","volume"] if c in data.columns]
        if _req:
            missing_ratio = float(data[_req].isnull().mean().max())
            for _c in _req:
                _nan = int(data[_c].isnull().sum())
                if _nan:
                    errors.append(f"必需列 {_c} 含 {_nan} 个缺失/NaN值")
                    score -= 30
        else:
            total_cells = data.size
            missing_cells = data.isnull().sum().sum()
            missing_ratio = missing_cells / total_cells if total_cells else 1.0

        if missing_ratio > rules["max_missing_ratio"]:
            errors.append(f"数据缺失比例过高: {missing_ratio:.2%}")
            score -= 30
        elif missing_ratio > 0:
            warnings.append(f"存在缺失数据: {missing_ratio:.2%}")
            score -= 10

        for col in ["open","high","low","close","volume"]:
            if col in data.columns and (pd.api.types.is_bool_dtype(data[col]) or any(isinstance(_x,bool) for _x in data[col].tolist())):
                errors.append(f"必需列 {col} 为bool类型"); score-=30
        # 非有限全检
        import numpy as _np
        for col in ["open", "high", "low", "close", "volume"]:
            if col in data.columns:
                _num=pd.to_numeric(data[col],errors='coerce')
                if _num.isna().any() and data[col].notna().any():
                    errors.append(f"必需列 {col} 含非数值"); score-=30; continue
                _inf = int(_np.isinf(_num.astype(float)).sum())
                if _inf:
                    errors.append(f"发现 {_inf} 个Inf非有限值在列 {col}")
                    score -= 30

        # 检查异常值
        price_columns = ["open", "high", "low", "close"]
        for col in price_columns:
            if col in data.columns:
                # 检查负价格
                negative_count = (data[col] <= 0).sum()
                if negative_count > 0:
                    errors.append(f"发现 {negative_count} 个非正价格在列 {col}")
                    score -= 20

                # 检查异常波动
                if len(data) > 1:
                    returns = data[col].pct_change().dropna()
                    extreme_returns = (abs(returns) > 0.5).sum()  # 50%以上变动
                    if extreme_returns > 0:
                        warnings.append(
                            f"发现 {extreme_returns} 个异常价格波动在列 {col}")
                        score -= 5

        return max(0, score)

    def _validate_signals(self, data: pd.DataFrame, signal_col: str,
                          errors: List[str], warnings: List[str]) -> float:
        """验证交易信号"""
        if signal_col not in data.columns:
            errors.append(f"缺少信号列: {signal_col}")
            return 0.0

        rules = self.validation_rules["signal_requirements"]
        score = 100.0

        signals = data[signal_col]
        if signals.dtype==bool or any(isinstance(_x,bool) for _x in signals.tolist()):
            errors.append('信号列为bool,不得冒充买卖信号'); return 0.0

        # 检查信号值的有效性
        valid_values = rules["valid_signal_values"]
        if signals.isna().any():
            errors.append(f"发现 {int(signals.isna().sum())} 个NaN信号,不得计为信号")
            score -= 30
        invalid_signals = ~signals.isin(valid_values) & signals.notna()
        if invalid_signals.any():
            invalid_count = invalid_signals.sum()
            errors.append(f"发现 {invalid_count} 个无效信号值")
            score -= 30

        # 检查信号频率
        non_zero_signals = ((signals != 0) & signals.notna()).sum()
        signal_frequency = non_zero_signals / len(signals)

        if signal_frequency < rules["min_signal_frequency"]:
            warnings.append(f"信号频率过低: {signal_frequency:.2%}")
            score -= 15
        elif signal_frequency > rules["max_signal_frequency"]:
            warnings.append(f"信号频率过高: {signal_frequency:.2%}")
            score -= 10

        # 检查信号连续性
        signal_changes = (signals.diff() != 0).sum()
        change_frequency = signal_changes / len(signals)

        if change_frequency > rules["signal_change_tolerance"]:
            warnings.append(f"信号变化过于频繁: {change_frequency:.2%}")
            score -= 10

        return max(0, score)

    def _validate_timeseries(self, data: pd.DataFrame,
                             errors: List[str], warnings: List[str]) -> float:
        """验证时间序列数据"""
        score = 100.0

        # 检查时间索引
        if not isinstance(data.index, pd.DatetimeIndex):
            _primary = next((c for c in ('datetime','date','timestamp','trade_date','time')
                             if c in data.columns), None)
            if _primary is not None:
                try:
                    _dc=data[_primary]
                    if pd.api.types.is_numeric_dtype(_dc) and not pd.api.types.is_bool_dtype(_dc):
                        _txt=_dc.map(lambda _v: str(int(_v)) if pd.notna(_v) and float(_v)==int(float(_v)) else str(_v))
                        time_series = pd.to_datetime(_txt, format='%Y%m%d', errors='raise')
                    else:
                        time_series = pd.to_datetime(_dc)
                except Exception:
                    errors.append("无法解析时间列")
                    return 0.0
            else:
                errors.append("未找到时间列")
                return 0.0  # 无时间不得判valid伪造1970日期
            # 无 DatetimeIndex 时其余时间列与首列逐行互核,冲突列不被掩盖
            for _dc_name in ('date','datetime','timestamp','trade_date','time'):
                if _dc_name in data.columns:
                    try:
                        _dc = data[_dc_name]
                        if pd.api.types.is_numeric_dtype(_dc) and not pd.api.types.is_bool_dtype(_dc):
                            _txt=_dc.map(lambda _v: str(int(_v)) if pd.notna(_v) and float(_v)==int(float(_v)) else str(_v))
                            _col_ts = pd.to_datetime(_txt, format='%Y%m%d', errors='raise')
                        else:
                            _col_ts = pd.to_datetime(_dc)
                        _ref = pd.DatetimeIndex(time_series)
                        _oth = pd.DatetimeIndex(_col_ts)
                        _ref_n = _ref.tz_convert('UTC').tz_localize(None) if _ref.tz is not None else _ref
                        _oth_n = _oth.tz_convert('UTC').tz_localize(None) if _oth.tz is not None else _oth
                        if (_ref.tz is None) != (_oth.tz is None) or len(_ref) != len(_oth) or not (_ref_n.values == _oth_n.values).all():
                            errors.append(f"时间列{_dc_name}与首时间列冲突")
                            score -= 40
                    except Exception:
                        errors.append(f"无法解析时间列{_dc_name}")
                        score -= 40
        else:
            time_series = data.index
            # 全时间列与索引互核取最差:timestamp/trade_date/time陈旧不被新鲜索引掩盖
            for _dc_name in ('date','datetime','timestamp','trade_date','time'):
                if _dc_name in data.columns:
                    try:
                        _dc = data[_dc_name]
                        if pd.api.types.is_numeric_dtype(_dc) and not pd.api.types.is_bool_dtype(_dc):
                            _txt=_dc.map(lambda _v: str(int(_v)) if pd.notna(_v) and float(_v)==int(float(_v)) else str(_v))
                            _col_ts = pd.to_datetime(_txt, format='%Y%m%d', errors='raise')
                        else:
                            _col_ts = pd.to_datetime(_dc)
                        _ref = pd.DatetimeIndex(time_series)
                        _oth = pd.DatetimeIndex(_col_ts)
                        _ref_n = _ref.tz_convert('UTC').tz_localize(None) if _ref.tz is not None else _ref
                        _oth_n = _oth.tz_convert('UTC').tz_localize(None) if _oth.tz is not None else _oth
                        if (_ref.tz is None) != (_oth.tz is None) or len(_ref) != len(_oth) or not (_ref_n.values == _oth_n.values).all():
                            errors.append(f"时间列{_dc_name}与索引冲突")
                            score -= 40
                    except Exception:
                        errors.append(f"无法解析时间列{_dc_name}")
                        score -= 40

        if pd.isna(time_series).any():
            errors.append("时间序列含NaT/空时间")
            score -= 40
        if not time_series.is_monotonic_increasing:
            errors.append("时间序列不是递增的")
            score -= 30

        # 未来日期不得冒充合格历史数据(iter217:统一未来门,
        # 超当前+5分钟/日线日期>今日即未来,不再容忍1天)
        try:
            _future = int(self._future_mask(time_series).sum())
        except Exception as e:
            errors.append(f"未来时间检查失败: {e}")
            score -= 40
            _future = 0
        if _future:
            errors.append(f"发现 {_future} 个未来时间点")
            score -= 40

        # 检查重复时间
        duplicates = time_series.duplicated().sum()
        if duplicates > 0:
            errors.append(f"发现 {duplicates} 个重复时间点")
            score -= 20

        # 检查时间间隔
        if len(time_series) > 1:
            time_diffs = time_series.diff().dropna()

            # 检查是否有异常的时间间隔
            median_diff = time_diffs.median()
            outlier_diffs = (time_diffs > median_diff * 3).sum()

            if outlier_diffs > 0:
                warnings.append(f"发现 {outlier_diffs} 个异常时间间隔")
                score -= 10

        return max(0, score)

    def _validate_market_data(self, data: pd.DataFrame, stock_code: str,
                              errors: List[str], warnings: List[str]) -> float:
        """验证市场数据合理性"""
        score = 100.0

        import numpy as _np
        for col in ["open", "high", "low", "close", "volume"]:
            if col in data.columns and pd.api.types.is_numeric_dtype(data[col]):
                _inf = int(_np.isinf(data[col].astype(float)).sum())
                if _inf:
                    errors.append(f"市场数据列 {col} 含 {_inf} 个Inf非有限值")
                    score -= 30
                _nan = int(data[col].isnull().sum())
                if _nan:
                    errors.append(f"市场数据列 {col} 含 {_nan} 个NaN缺失值")
                    score -= 30

        # OHLC关系验证
        if all(col in data.columns for col in ["open", "high", "low", "close"]):
            # High应该是最高价
            invalid_high = (
                data["high"] < data[["open", "close"]].max(axis=1)).sum()
            if invalid_high > 0:
                errors.append(f"发现 {invalid_high} 条记录的最高价不正确")
                score -= 20

            # Low应该是最低价
            invalid_low = (
                data["low"] > data[["open", "close"]].min(axis=1)).sum()
            if invalid_low > 0:
                errors.append(f"发现 {invalid_low} 条记录的最低价不正确")
                score -= 20

        # 成交量验证
        if "volume" in data.columns:
            # 检查负成交量
            negative_volume = (data["volume"] < 0).sum()
            if negative_volume > 0:
                errors.append(f"发现 {negative_volume} 条负成交量记录")
                score -= 15

            # 检查异常成交量
            if len(data) > 20:
                volume_ma = data["volume"].rolling(20).mean()
                extreme_volume = (data["volume"] > volume_ma * 10).sum()
                if extreme_volume > 0:
                    warnings.append(f"发现 {extreme_volume} 个异常成交量")
                    score -= 5

        # 停牌检测：连续日价格不变且成交量为0
        if all(col in data.columns for col in ["open", "high", "low", "close", "volume"]):
            price_unchanged = (
                (data["open"] == data["close"]) &
                (data["high"] == data["low"]) &
                (data["open"] == data["high"])
            )
            zero_volume = (data["volume"] == 0)
            suspension_mask = price_unchanged & zero_volume
            suspension_count = suspension_mask.sum()
            if suspension_count > 0:
                suspension_pct = suspension_count / len(data)
                if suspension_pct > 0.05:
                    errors.append(f"发现 {suspension_count} 个疑似停牌日（{suspension_pct:.1%}），可能影响回测准确性")
                    score -= 15
                else:
                    warnings.append(f"发现 {suspension_count} 个疑似停牌日（{suspension_pct:.1%}）")

        # 涨跌停边界检测
        if "close" in data.columns and len(data) > 1:
            daily_change = data["close"].pct_change().dropna()
            if len(daily_change) > 0:
                limit_up = (daily_change >= 0.098)
                limit_down = (daily_change <= -0.098)
                limit_up_count = limit_up.sum()
                limit_down_count = limit_down.sum()
                limit_total = limit_up_count + limit_down_count
                if limit_total > 0:
                    limit_pct = limit_total / len(daily_change)
                    if limit_pct > 0.10:
                        warnings.append(
                            f"发现 {limit_total} 个涨跌停日（涨停{limit_up_count}跌停{limit_down_count}，{limit_pct:.1%}），"
                            f"可能影响交易执行"
                        )
                        score -= 10

        # 交易量为0边界检测
        if "volume" in data.columns and len(data):
            _vol_num = pd.to_numeric(data["volume"], errors='coerce')
            zero_vol_count = int((_vol_num == 0).sum())
            if zero_vol_count > 0:
                zero_vol_pct = zero_vol_count / len(data)
                if zero_vol_pct > 0.5:
                    # 过半零量(全零量价格照涨)不可交易,升error并封顶,
                    # 不得 valid 高分冒充可成交数据
                    errors.append(
                        f"零成交量占比过高（{zero_vol_pct:.1%}），过半日期无法正常交易,数据未评估")
                    score = min(score - 40, 40.0)
                elif zero_vol_pct > 0.05:
                    warnings.append(
                        f"发现 {zero_vol_count} 个交易量为0的日期（{zero_vol_pct:.1%}），无法正常交易"
                    )
                    score -= 10
                else:
                    warnings.append(f"发现 {zero_vol_count} 个交易量为0的日期")

        return max(0, score)

    def _determine_quality_level(self, score: float) -> BacktestDataQuality:
        """确定数据质量等级"""
        if score >= 95:
            return BacktestDataQuality.EXCELLENT
        elif score >= 85:
            return BacktestDataQuality.GOOD
        elif score >= 70:
            return BacktestDataQuality.FAIR
        else:
            return BacktestDataQuality.POOR

    def _generate_suggestions(self, metrics: Dict[str, Any],
                              errors: List[str], warnings: List[str]) -> List[str]:
        """生成改进建议"""
        suggestions = []

        # 缺指标=未评估(iter190):不得默认满分100静默无建议
        def _score(_k):
            _v = metrics.get(_k) if isinstance(metrics, dict) else None
            if isinstance(_v, bool) or not isinstance(_v, (int, float)) \
                    or _v != _v or abs(_v) == float('inf'):
                return None
            return float(_v)
        for _k, _label, _advice in (
                ("structure_score", "数据结构", "建议检查数据结构和必需列"),
                ("quality_score", "数据质量", "建议进行数据清洗，处理缺失值和异常值"),
                ("signal_score", "信号", "建议优化交易信号的生成逻辑"),
                ("timeseries_score", "时间序列", "建议检查时间序列的连续性和准确性"),
                ("market_score", "市场数据", "建议验证市场数据的OHLC关系和成交量")):
            _v = _score(_k)
            if _v is None:
                suggestions.append(f"{_label}指标缺失未评估，不得按满分处理")
            elif _v < 90:
                suggestions.append(_advice)

        # 基于错误和警告生成建议
        if len(errors) > 0:
            suggestions.append("存在严重数据问题，建议重新获取或清洗数据")

        if len(warnings) > 5:
            suggestions.append("数据质量问题较多，建议进行全面的数据质量检查")

        return suggestions

    def validate_backtest_results(self, results: pd.DataFrame,
                                  trades: List[Dict]) -> BacktestValidationResult:
        """
        验证回测结果

        Args:
            results: 回测结果DataFrame
            trades: 交易记录列表

        Returns:
            BacktestValidationResult: 验证结果
        """
        start_time = datetime.now()
        errors = []
        warnings = []
        suggestions = []
        metrics = {}

        try:
            rules = self.validation_rules["performance_requirements"]

            # 验证交易次数
            trade_count = len(trades)
            if trade_count < rules["min_trades"]:
                errors.append(
                    f"交易次数不足未评估: {trade_count} < {rules['min_trades']}")
            if results is not None and len(results) < 2:
                errors.append("权益样本不足2行未评估")
            # trades 内容校验:空dict凑数不得满分
            _bad_trades=0; _seen_trades=set(); _trade_identities=[]; _trade_times=[]
            _seen_order_ids={}
            for _t in (trades or []):
                if not isinstance(_t, dict) or not _t:
                    _bad_trades+=1; continue
                # 别名字段全互核:price/exec_price/fill_price/
                # filled_price、quantity/volume/amount/
                # filled_quantity/shares、timestamp/date/time/
                # trade_time/executed_at、side/action/direction/
                # order_side 任一冲突计坏记录,不取首列掩盖冲突账本
                # (迭代212扩别名集)
                _px_vals=[_t[_k] for _k in ('price','exec_price',
                                            'fill_price','filled_price')
                          if _k in _t]
                _qty_vals=[_t[_k] for _k in ('quantity','volume','amount',
                                             'filled_quantity','shares')
                           if _k in _t]
                _tm_vals=[_t[_k] for _k in ('timestamp','date','time',
                                            'trade_time','executed_at')
                          if _k in _t]
                _px=_px_vals[0] if _px_vals else None
                _qty=_qty_vals[0] if _qty_vals else None
                _tm=_tm_vals[0] if _tm_vals else None
                _alias_bad=False
                import math as _ma
                import numbers as _na
                for _vals in (_px_vals, _qty_vals):
                    if any(_v is None or isinstance(_v,bool)
                           or type(_v).__name__=='bool_'
                           or not isinstance(_v,_na.Real)
                           or not _ma.isfinite(float(_v))
                           for _v in _vals):
                        _alias_bad=True
                    elif len({float(_v) for _v in _vals}) > 1:
                        _alias_bad=True
                _tm_parsed=[]
                for _v in _tm_vals:
                    _p=pd.to_datetime(_v,errors='coerce') \
                        if not isinstance(_v,bool) else pd.NaT
                    if pd.isna(_p):
                        _alias_bad=True
                    else:
                        _tm_parsed.append(pd.Timestamp(_p))
                if len(_tm_parsed) > 1:
                    if len({_p.normalize() for _p in _tm_parsed}) > 1:
                        _alias_bad=True
                    _intra=[_p for _p in _tm_parsed
                            if _p != _p.normalize()]
                    if len(set(_intra)) > 1:
                        _alias_bad=True
                # 方向别名归一:数值 1/-1 与 buy/sell 等价,long~buy、
                # short~sell 同向不误杀;bool 方向计坏
                def _norm_side(_v):
                    if isinstance(_v, bool) or type(_v).__name__ == 'bool_':
                        return None
                    if isinstance(_v, (int, float)):
                        if _v == 1:
                            return 'buy'
                        if _v == -1:
                            return 'sell'
                        return None
                    _s = str(getattr(_v, 'value', _v)).strip().lower()
                    return {'b': 'buy', '买入': 'buy', 'long': 'buy',
                            'open_long': 'buy', '1': 'buy',
                            's': 'sell', '卖出': 'sell', 'short': 'sell',
                            'close_long': 'sell', '-1': 'sell',
                            'close_short': 'cover'}.get(_s, _s)
                _side_raw=[_t[_k] for _k in ('side','action','direction',
                                             'order_side')
                           if _k in _t and _t[_k] is not None
                           and str(_t[_k]).strip() != '']
                _side_norm=[_norm_side(_v) for _v in _side_raw]
                if any(_v is None for _v in _side_norm) \
                        or len(set(_side_norm)) > 1:
                    _alias_bad=True
                if _alias_bad:
                    _bad_trades+=1; continue
                # status 白名单+标记门(迭代215):trades 是已成交
                # 记录,pending/cancelled/failed 等非成交状态与
                # success=False/degraded/error 标记计坏记录;
                # 无 status 旧契约照常
                from core.bool_parsing import (
                    markers_bad as _mb_bv,
                    is_valid_bool_value as _ivb_bv,
                    strict_bool as _sb_bv)
                _marker_bad = _mb_bv(
                    _t.get, lambda _k: _k in _t and _t.get(_k) is not None)
                for _k in ('success', 'ok'):
                    if _t.get(_k) is not None and (
                            not _ivb_bv(_t.get(_k))
                            or not _sb_bv(_t.get(_k))):
                        _marker_bad = True
                _status_vals = [str(getattr(_t[_k], 'value', _t[_k]))
                                .strip().lower()
                                for _k in ('status', 'state',
                                           'order_status')
                                if _k in _t and _t[_k] is not None
                                and str(getattr(
                                    _t[_k], 'value', _t[_k])).strip() != '']
                if _marker_bad or len(set(_status_vals)) > 1 or (
                        _status_vals and _status_vals[0] not in (
                            'filled', 'partially_filled', 'partial_filled',
                            'executed', 'completed', 'complete', 'done',
                            'success', 'succeeded', 'ok', 'simulated')):
                    _bad_trades+=1; continue
                # order_id 别名互核:同单多 id 列冲突计坏
                _oid_vals = [_t[_k] for _k in (
                    'order_id', 'trade_id', 'client_order_id')
                    if _k in _t and _t[_k] is not None
                    and str(_t[_k]).strip() != '']
                if any(isinstance(_v, bool) for _v in _oid_vals) \
                        or len({str(_v).strip() for _v in _oid_vals}) > 1:
                    _bad_trades+=1; continue
                _order_id = (str(_oid_vals[0]).strip()
                             if _oid_vals else None)
                _id_vals=[_t[_k] for _k in ('symbol','code','ts_code','stock_code') if _k in _t]
                _sym=_id_vals[0] if _id_vals else None
                # 身份列全列两两互核:任一列空/无效或与其它列冲突(裸码桥接
                # SH/SZ 亦冲突)计坏记录,不只取首列假满分
                if _id_vals:
                    from core.symbol_identity import (
                        canonical_key as _ck2,
                        is_valid_identity_value as _iiv_tr)
                    # 成交身份逐值严检(iter223):000001.SH/
                    # 600000.XX/占位词计坏成交,不满分
                    if any(not _iiv_tr(_v) or _ck2(_v) is None
                           for _v in _id_vals) \
                            or any(not self._identity_strict_equal(
                                       _id_vals[_i], _id_vals[_j])
                                   for _i in range(len(_id_vals))
                                   for _j in range(_i+1, len(_id_vals))):
                        _bad_trades+=1; continue
                _side=_side_norm[0] if _side_norm else ''
                if _px is None or _qty is None or _tm is None or not _sym \
                        or _side not in ('buy','sell','cover','close','open') \
                        or isinstance(_px,str) or isinstance(_qty,str):
                    _bad_trades+=1; continue
                try:
                    import math as _mt
                    if isinstance(_px,bool) or isinstance(_qty,bool) or not _mt.isfinite(float(_px)) or not _mt.isfinite(float(_qty)) or float(_px)<=0 or float(_qty)<=0:
                        _bad_trades+=1; continue
                    _ts=pd.to_datetime(_tm,errors='coerce')
                    # iter217:成交时间统一未来门(超当前+5分钟/
                    # 日线日期>今日计坏记录,不再容忍未来1天)
                    if pd.isna(_ts) or self._is_future_ts(_ts):
                        _bad_trades+=1; continue
                    _trade_identities.append(list(_id_vals))
                    _trade_times.append(pd.Timestamp(_ts))
                    # 去重键身份 canonical+方向归一:600000.SH/buy 与
                    # SH600000/b(及裸码600000)是同一成交,别名不得
                    # 绕过去重垫成交数
                    from core.symbol_identity import (
                        a_share_market_code as _amc_dedup,
                        canonical_key as _ck_dedup)
                    _id_best = max(_id_vals, key=lambda v: len(str(v)))
                    _mkt_d, _code_d = _amc_dedup(_id_best)
                    _id_key = (f'{_code_d}.{_mkt_d}' if _mkt_d
                               else _ck_dedup(_id_best))
                    _side_key = {'b': 'buy', '买入': 'buy',
                                 's': 'sell', '卖出': 'sell'}.get(
                                     _side, _side)
                    _key = (str(_ts), float(_px), float(_qty),
                            _side_key, _id_key)
                    # order_id 纳入去重:同 id 异价/异向/异票是账本
                    # 冲突计坏,不得垫成交数;同价部分成交(异量/异时)
                    # 合法不误杀,完全相同记录由下方去重键计坏
                    if _order_id is not None:
                        _prev = _seen_order_ids.get(_order_id)
                        if _prev is not None and (
                                _prev[1] != _key[1]
                                or _prev[3] != _key[3]
                                or _prev[4] != _key[4]):
                            _bad_trades+=1; continue
                        _seen_order_ids.setdefault(_order_id, _key)
                    if _key in _seen_trades:
                        _bad_trades+=1; continue
                    _seen_trades.add(_key)
                except Exception:
                    _bad_trades+=1
            if _bad_trades:
                errors.append(f'trades含{_bad_trades}条缺字段/坏价量记录,未评估')
            if results is not None and 2 <= len(results) < 20:
                warnings.append('权益样本不足20行,夏普等指标未充分评估')
                metrics['sharpe_ratio']=None

            if results is None or len(results) == 0:
                errors.append("回测结果为空,未评估不得满分")
            _equity_bool = (
                results is not None and len(results) > 0
                and 'equity' in results.columns
                and (results['equity'].dtype == bool
                     or (results['equity'].dtype == object
                         and results['equity'].map(
                             lambda v: isinstance(v, bool)
                             or type(v).__name__ == 'bool_').any())))
            if _equity_bool:
                errors.append("equity含bool值,权益未评估")
            if results is None or len(results) == 0:
                pass  # 上方已报空
            elif 'equity' not in results.columns:
                errors.append("回测结果缺equity列")
            elif _equity_bool:
                pass  # 上方已报bool equity
            elif not np.isfinite(pd.to_numeric(results['equity'], errors='coerce')).all():
                errors.append("equity含非有限值")
            elif (pd.to_numeric(results['equity'], errors='coerce') <= 0).any():
                errors.append("equity含非正值(爆仓/数据错误)")
            # 时间/身份门:乱序/未来/重复日期、多标的混排不得满分valid
            if results is not None and len(results) > 0:
                _idx = results.index if isinstance(results.index, pd.DatetimeIndex) else None
                # 全部时间列与 DatetimeIndex 逐行互核:陈旧/冲突列不得被
                # 首列或新鲜索引掩盖
                _axes = {}
                if _idx is not None:
                    _axes['index'] = pd.Series(_idx)
                for _tcol in ('date','timestamp','time','datetime','trade_date'):
                    if _tcol in results.columns:
                        _dc = results[_tcol]
                        if pd.api.types.is_numeric_dtype(_dc) and not pd.api.types.is_bool_dtype(_dc):
                            _axes[_tcol] = pd.to_datetime(_dc.astype(str), format='%Y%m%d', errors='coerce')
                        else:
                            _axes[_tcol] = pd.to_datetime(_dc, errors='coerce')
                if not _axes:
                    errors.append('结果缺时间列/时间索引,时序未评估不得满分')
                else:
                    _ref_name, _ref = next(iter(_axes.items()))
                    for _an, _ax in _axes.items():
                        if _ax.isna().any():
                            errors.append(f'结果时间轴{_an}含不可解析值,未评估'); continue
                        if not _ax.is_monotonic_increasing:
                            errors.append(f'结果时间轴{_an}乱序,指标按行序计算无效')
                        if _ax.duplicated().any():
                            errors.append(f'结果时间轴{_an}重复')
                        # iter217:结果时间轴统一未来门(全轴计数,
                        # 不只看最大值——乱序轴的未来点也不漏)
                        _n_future = int(self._future_mask(_ax).sum())
                        if _n_future:
                            errors.append(
                                f'结果时间轴{_an}含{_n_future}个未来日期')
                        if _an != _ref_name and not _ref.isna().any():
                            def _norm(_s):
                                _d = pd.DatetimeIndex(_s)
                                return _d.tz_convert('UTC').tz_localize(None) if _d.tz is not None else _d
                            _a, _b = _norm(_ref), _norm(_ax)
                            _tz_conflict = (pd.DatetimeIndex(_ref).tz is None) != (pd.DatetimeIndex(_ax).tz is None)
                            if _tz_conflict or len(_a) != len(_b) or not (_a.values == _b.values).all():
                                errors.append(f'结果时间轴{_an}与{_ref_name}逐行冲突,未评估')
                if any(c in results.columns for c in ('symbol','code','stock_code','ts_code')):
                    try:
                        from core.symbol_identity import validate_identity_columns as _vic
                        _vic(results)
                    except Exception as _ie:
                        errors.append(f'结果身份列互核失败: {_ie}')
                for _idc in ('symbol','code','stock_code','ts_code'):
                    if _idc in results.columns:
                        _vals = [str(v).strip().upper() for v in results[_idc]
                                 if str(v).strip() and str(v).strip().lower() not in ('nan','none','<na>')]
                        if len(_vals) != len(results):
                            errors.append(f'结果身份列{_idc}含空值')
                        elif len(set(_vals)) > 1:
                            from core.symbol_identity import symbols_match as _sm
                            _u = list(set(_vals))
                            if any(not _sm(_u[0], x) for x in _u[1:]):
                                errors.append(f'结果身份列{_idc}多标的混排')
            # trades↔results 互核:错票/远古成交不得与本结果拼满分valid
            if _trade_identities or _trade_times:
                _res_id_vals = []
                if results is not None and len(results):
                    for _idc in ('symbol', 'code', 'stock_code', 'ts_code'):
                        if _idc in results.columns:
                            for _v in results[_idc]:
                                if _v is not None and str(_v).strip() and \
                                        str(_v).strip().lower() not in ('nan', 'none', '<na>'):
                                    _res_id_vals.append(_v)
                if not _res_id_vals:
                    errors.append('结果无身份列,trades身份未评估不得满分')
                else:
                    _uniq_res = list(dict.fromkeys(str(_v) for _v in _res_id_vals))
                    _mismatch = 0
                    for _id_vals in _trade_identities:
                        for _tv in _id_vals:
                            # 裸码推断市场全等,错市场错票(iter223)
                            if any(not self._identity_strict_equal(_tv, _rv) for _rv in _uniq_res):
                                _mismatch += 1
                                break
                    if _mismatch:
                        errors.append(
                            f'trades含{_mismatch}条与results身份不符的错票成交')
                # 时间范围:成交须落 results 时间区间内(全轴取并集边界,
                # 轴冲突已另行报错);无时间轴已报错,不重复刷
                try:
                    _axes_all = locals().get('_axes') or {}
                except Exception:
                    _axes_all = {}
                if _trade_times and _axes_all:
                    _mins, _maxs, _tz_bad = [], [], False
                    for _ax in _axes_all.values():
                        _axv = pd.DatetimeIndex(_ax)
                        if _axv.isna().any():
                            continue
                        _mins.append(_axv.min()); _maxs.append(_axv.max())
                    if _mins:
                        def _norm_ts(_t):
                            _t = pd.Timestamp(_t)
                            return (_t.tz_convert('UTC').tz_localize(None)
                                    if _t.tzinfo is not None else _t)
                        _lo = min(_norm_ts(_t) for _t in _mins)
                        _hi = max(_norm_ts(_t) for _t in _maxs)
                        _res_tz = any(pd.Timestamp(_t).tzinfo is not None
                                      for _t in _mins + _maxs)
                        _out_range = 0
                        for _tt in _trade_times:
                            if (pd.Timestamp(_tt).tzinfo is not None) != _res_tz:
                                _tz_bad = True
                                continue
                            _tn = _norm_ts(_tt)
                            if _tn < _lo or _tn > _hi:
                                _out_range += 1
                        if _tz_bad:
                            errors.append('trades时间时区与results不一致,时间未评估')
                        if _out_range:
                            errors.append(
                                f'trades含{_out_range}条落在results时间区间外的成交')
            # 验证回测结果的合理性(bool equity不算指标冒充评估)
            if _equity_bool:
                metrics['max_drawdown']=None
                metrics['sharpe_ratio']=None
            if results is not None and 'equity' in results.columns \
                    and not _equity_bool:
                equity_series = results['equity']

                # 计算最大回撤
                running_max = equity_series.cummax()
                drawdown = (equity_series - running_max) / running_max
                max_drawdown = abs(drawdown.min())

                metrics['max_drawdown']=float(max_drawdown)
                if max_drawdown > rules["max_drawdown_threshold"]:
                    (errors if self.validation_level in (BacktestValidationLevel.STRICT,BacktestValidationLevel.PROFESSIONAL) else warnings).append(f"最大回撤过大: {max_drawdown:.2%}")
                if len(equity_series)>2:
                    _r=equity_series.pct_change().dropna(); _sd=float(_r.std()) if len(_r)>1 else 0
                    _sharpe=float(_r.mean()/_sd*np.sqrt(252)) if _sd>0 else None
                    if _sharpe is not None and (not np.isfinite(_sharpe)
                                                or abs(_sharpe) > 20.0):
                        # 常数收益std≈0吹出天文夏普:极端判未评估,
                        # 不交付1e14级假指标(封顶披露亦可,此处更严)
                        metrics['sharpe_ratio']=None
                        metrics['sharpe_unevaluated']='extreme_std_near_zero'
                        errors.append('夏普极端未评估(收益方差近0,指标不可信)')
                    else:
                        metrics['sharpe_ratio']=_sharpe
                        if _sharpe is None: errors.append('夏普未评估(收益方差为0)')
                        elif _sharpe < rules['min_sharpe_threshold']: errors.append(f"夏普过低: {_sharpe:.2f}")

                # 计算收益率波动
                if len(equity_series) > 1:
                    returns = equity_series.pct_change().dropna()
                    volatility = returns.std() * np.sqrt(252)  # 年化波动率

                    if volatility > rules["max_volatility_threshold"]:
                        warnings.append(f"波动率过高: {volatility:.2%}")

            # 计算结果质量得分
            result_score = 100.0 - len(errors) * 25 - len(warnings) * 10
            result_score = max(0, result_score)

            quality_level = self._determine_quality_level(result_score)

            return BacktestValidationResult(
                is_valid=len(errors) == 0,
                quality_score=result_score,
                quality_level=quality_level,
                errors=errors,
                warnings=warnings,
                suggestions=suggestions,
                metrics={**{k: (v if v is None or isinstance(v, str)
                                 or (isinstance(v, (int, float))
                                     and not isinstance(v, bool)
                                     and np.isfinite(v)) else None)
                             for k, v in metrics.items()},
                         "result_score": result_score,
                         "trade_count": trade_count},
                validation_time=start_time
            )

        except Exception as e:
            logger.error(f"回测结果验证异常: {str(e)}")
            return BacktestValidationResult(
                is_valid=False,
                quality_score=0.0,
                quality_level=BacktestDataQuality.POOR,
                errors=[f"验证过程异常: {str(e)}"],
                warnings=[],
                suggestions=["请检查回测结果格式"],
                metrics={},
                validation_time=start_time
            )

# 便捷函数

def create_backtest_validator(validation_level: BacktestValidationLevel = BacktestValidationLevel.PROFESSIONAL) -> ProfessionalBacktestValidator:
    """
    创建回测验证器实例

    Args:
        validation_level: 验证级别

    Returns:
        ProfessionalBacktestValidator: 回测验证器实例
    """
    return ProfessionalBacktestValidator(validation_level=validation_level)

def validate_backtest_data(data: pd.DataFrame, signal_col: str = 'signal',
                           stock_code: str = None) -> BacktestValidationResult:
    """
    快速验证回测数据

    Args:
        data: 回测数据
        signal_col: 信号列名
        stock_code: 股票代码

    Returns:
        BacktestValidationResult: 验证结果
    """
    validator = create_backtest_validator()
    return validator.validate_backtest_data(data, signal_col, stock_code)

def validate_backtest_parameters(params: Dict[str, Any]) -> BacktestValidationResult:
    """
    快速验证回测参数

    Args:
        params: 回测参数字典

    Returns:
        BacktestValidationResult: 验证结果
    """
    validator = create_backtest_validator()
    return validator.validate_backtest_parameters(params)
