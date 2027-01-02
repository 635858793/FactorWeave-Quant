"""
标准数据源插件模板

为FactorWeave-Quant系统提供标准化的数据源插件开发模板，
确保所有数据源插件都遵循统一的接口规范和最佳实践。

作者: FactorWeave-Quant团队
版本: 1.0
日期: 2024-09-17
"""

import pandas as pd
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Union
from dataclasses import dataclass, field

from loguru import logger
from core.data_source_extensions import IDataSourcePlugin, PluginInfo, HealthCheckResult, ConnectionInfo
from core.plugin_types import AssetType, DataType, PluginType
from core.cache_freshness import is_fresh_ts


def _validate_plugin_config_field(key, value):
    """PluginConfig直构与update_config共用校验,返回归一值,非法抛ValueError。"""
    import math as _math
    from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
    _bool_fields = {'enable_cache', 'enable_data_validation', 'enable_anomaly_detection'}
    _num_fields = {'timeout', 'retry_count', 'rate_limit_requests',
                   'rate_limit_period', 'cache_ttl', 'min_data_quality_score'}
    if key in _bool_fields:
        if not _ivb(value):
            raise ValueError(f"布尔配置非法: {key}={value!r}")
        return _sb(value)  # "false"归一False,不因真值启用校验/缓存
    if key in _num_fields:
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _math.isfinite(float(value)) or float(value) < 0:
            raise ValueError(f"数值配置非法: {key}={value!r}")
        if key in ('timeout', 'rate_limit_period', 'rate_limit_requests', 'cache_ttl') and float(value) <= 0:
            raise ValueError(f"配置{key}须>0")
        if key in ('retry_count', 'rate_limit_requests') and not isinstance(value, int):
            raise ValueError(f"配置{key}须整数")
        if key == 'min_data_quality_score' and float(value) > 1:
            raise ValueError("min_data_quality_score须<=1")
        return value
    if key in ('api_endpoint', 'api_key'):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"配置{key}须字符串")
        return value
    if key in ('supported_markets', 'supported_frequencies'):
        if not isinstance(value, list) or not value or not all(
                isinstance(x, str) and x.strip() for x in value):
            raise ValueError(f"配置{key}须非空字符串列表")
        return list(value)
    raise ValueError(f"未知配置键: {key}")


@dataclass
class PluginConfig:
    """插件配置基类"""
    api_endpoint: str = ""
    api_key: Optional[str] = None
    timeout: int = 30
    retry_count: int = 3
    rate_limit_requests: int = 100
    rate_limit_period: int = 60  # 秒
    enable_cache: bool = True
    cache_ttl: int = 300  # 秒

    # 数据源特定配置
    supported_markets: List[str] = field(default_factory=lambda: ["SH", "SZ"])
    supported_frequencies: List[str] = field(default_factory=lambda: ["1m", "5m", "15m", "30m", "60m", "D", "W", "M"])

    # 质量控制配置
    min_data_quality_score: float = 0.8
    enable_data_validation: bool = True
    enable_anomaly_detection: bool = True

    def __post_init__(self):
        # 直构不得绕过update_config校验:NaN阈值会让健康检查恒不报警
        for _k in ('api_endpoint', 'api_key', 'timeout', 'retry_count',
                   'rate_limit_requests', 'rate_limit_period', 'enable_cache',
                   'cache_ttl', 'supported_markets', 'supported_frequencies',
                   'min_data_quality_score', 'enable_data_validation',
                   'enable_anomaly_detection'):
            setattr(self, _k, _validate_plugin_config_field(_k, getattr(self, _k)))


class StandardDataSourcePlugin(IDataSourcePlugin, ABC):
    """
    标准数据源插件基类

    提供数据源插件的标准实现框架，包括：
    1. 连接管理
    2. 数据获取标准化
    3. 错误处理
    4. 性能监控
    5. 数据质量验证
    """

    def __init__(self, plugin_id: str, plugin_name: str, config: PluginConfig = None):
        """
        初始化标准数据源插件

        Args:
            plugin_id: 插件唯一标识
            plugin_name: 插件显示名称
            config: 插件配置
        """
        self.plugin_id = plugin_id
        self.plugin_name = plugin_name
        self.config = config or PluginConfig()

        # 连接状态
        self._is_connected = False
        self._connection_info = None
        self._last_connection_time = None

        # 连接验证防抖 (R259: R247 "数据级验证 + 30s 防抖" 下沉基类)
        # 默认钩子 _test_connection() 回退标志位, 行为与纯标志位一致; 子类可覆写为数据级验证
        self._connection_verify_interval = timedelta(seconds=30)
        self._last_connection_verify_time = None

        # 性能统计
        self._stats = {
            "total_requests": 0,
            "successful_requests": 0,
            "failed_requests": 0,
            "avg_response_time": 0.0,
            "last_request_time": None
        }

        # 健康状态
        self._last_health_check = None
        self._last_health_result = None
        self._health_check_interval = timedelta(minutes=5)

        # 数据质量监控
        self._quality_stats = {
            "avg_quality_score": None,  # 未实测不假设满分
            "quality_samples": 0,
            "anomaly_count": 0,
            "validation_failures": 0
        }

        # 日志器
        self.logger = logger.bind(plugin=plugin_id)

        self.logger.info(f"标准数据源插件初始化: {plugin_name}")

    @property
    def plugin_info(self) -> PluginInfo:
        """获取插件信息"""
        return PluginInfo(
            id=self.plugin_id,
            name=self.plugin_name,
            version=self.get_version(),
            description=self.get_description(),
            author=self.get_author(),
            supported_asset_types=self.get_supported_asset_types(),
            supported_data_types=self.get_supported_data_types(),
            capabilities={
                **self.get_capabilities(),
                'plugin_type': PluginType.DATA_SOURCE,
                'priority': self.get_priority(),
                'weight': self.get_weight()
            }
        )

    # 抽象方法 - 子类必须实现
    @abstractmethod
    def get_version(self) -> str:
        """获取插件版本"""
        pass

    @abstractmethod
    def get_description(self) -> str:
        """获取插件描述"""
        pass

    @abstractmethod
    def get_author(self) -> str:
        """获取插件作者"""
        pass

    @abstractmethod
    def get_supported_asset_types(self) -> List[AssetType]:
        """获取支持的资产类型"""
        pass

    @abstractmethod
    def get_supported_data_types(self) -> List[DataType]:
        """获取支持的数据类型"""
        pass

    @abstractmethod
    def get_capabilities(self) -> Dict[str, Any]:
        """获取插件能力"""
        pass

    @abstractmethod
    def _internal_connect(self, **kwargs) -> bool:
        """内部连接实现 - 子类实现具体连接逻辑"""
        pass

    @abstractmethod
    def _internal_disconnect(self) -> bool:
        """内部断开连接实现 - 子类实现具体断开逻辑"""
        pass

    @abstractmethod
    def _internal_get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """内部获取资产列表实现"""
        pass

    @abstractmethod
    def _internal_get_kdata(self, symbol: str, freq: str = "D",
                            start_date: str = None, end_date: str = None,
                            count: int = None) -> pd.DataFrame:
        """内部获取K线数据实现"""
        pass

    @abstractmethod
    def _internal_get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """内部获取实时行情实现"""
        pass

    # 可选实现的方法
    def get_priority(self) -> int:
        """获取插件优先级 (数值越小优先级越高)"""
        return 50

    def get_weight(self) -> float:
        """获取插件权重"""
        return 1.0

    def get_default_config(self) -> Dict[str, Any]:
        """获取默认配置"""
        return {
            "api_endpoint": self.config.api_endpoint,
            "timeout": self.config.timeout,
            "retry_count": self.config.retry_count,
            "rate_limit_requests": self.config.rate_limit_requests,
            "rate_limit_period": self.config.rate_limit_period,
            "enable_cache": self.config.enable_cache,
            "cache_ttl": self.config.cache_ttl,
            "supported_markets": list(self.config.supported_markets or []),
            "supported_frequencies": list(self.config.supported_frequencies or [])
        }

    # IDataSourcePlugin接口实现
    def connect(self, **kwargs) -> bool:
        """连接数据源"""
        try:
            self.logger.info(f"尝试连接数据源: {self.plugin_name}")

            # 调用子类的具体连接实现
            from core.bool_parsing import receipt_ok as _rok
            result = _rok(self._internal_connect(**kwargs))

            if result:
                self._is_connected = True
                self._last_connection_time = datetime.now()
                self._last_connection_verify_time = self._last_connection_time
                self._connection_info = self._create_connection_info()
                self.logger.info(f"数据源连接成功: {self.plugin_name}")
            else:
                self._is_connected = False
                self.logger.error(f"数据源连接失败: {self.plugin_name}")

            return result

        except Exception as e:
            self._is_connected = False
            self.logger.error(f"数据源连接异常: {self.plugin_name} - {e}")
            return False

    def disconnect(self) -> bool:
        """断开数据源连接"""
        try:
            self.logger.info(f"断开数据源连接: {self.plugin_name}")

            from core.bool_parsing import receipt_ok as _rok
            result = _rok(self._internal_disconnect())
            self._is_connected = False
            self._last_connection_verify_time = None
            self._connection_info = None
            self._last_health_result = None
            self._last_health_check = None
            if result:
                self.logger.info(f"数据源断开成功: {self.plugin_name}")
            else:
                self.logger.error(f"数据源断开失败(已标未连接): {self.plugin_name}")
            return result
        except Exception as e:
            self._is_connected = False
            self._last_connection_verify_time = None
            self._last_health_result = None
            self._last_health_check = None
            self.logger.error(f"数据源断开异常: {self.plugin_name} - {e}")
            return False

    def is_connected(self) -> bool:
        """检查连接状态

        R259 下沉: 30s 防抖 + 可插拔数据级验证钩子 _test_connection()。
        默认钩子回退标志位, 行为与纯标志位一致; 子类覆写钩子后启用真实取数验证。
        """
        if not self._is_connected:
            return False
        now = datetime.now()
        if self._last_connection_verify_time is not None:
            _age=(now - self._last_connection_verify_time).total_seconds()
            _iv=self._connection_verify_interval.total_seconds() if hasattr(self._connection_verify_interval,'total_seconds') else float(self._connection_verify_interval)
            if _age < -60:
                self._is_connected=False; self._last_connection_verify_time=None
                return False  # 未来验证时间不冒充新鲜连接
            if 0 <= _age < _iv:
                return True
        try:
            from core.bool_parsing import receipt_ok as _rok
            verified = _rok(self._test_connection())
        except Exception:
            self.logger.error(f"连接验证异常: {self.plugin_name}", exc_info=True)
            verified = False
        if verified:
            self._last_connection_verify_time = now
        else:
            self._is_connected = False
        return verified

    def _test_connection(self) -> bool:
        """连接可用性验证钩子; 默认无探针返回False未验证(子类须覆写数据级验证)"""
        return False

    def get_connection_info(self) -> ConnectionInfo:
        _live = self.is_connected()
        if self._connection_info is not None:
            import copy as _c
            _info = _c.deepcopy(self._connection_info)
            try:
                _info.is_connected = _live
            except Exception:
                pass
            return _info
        return ConnectionInfo(
            is_connected=_live,
            connection_time=self._last_connection_time,
            last_activity=getattr(self, '_last_activity', None),
            connection_params={
                'endpoint': self.config.api_endpoint,
                'plugin_id': self.plugin_id
            }
        )

    def health_check(self) -> HealthCheckResult:
        """健康检查"""
        try:
            current_time = datetime.now()

            # 检查是否需要进行健康检查
            if (self._last_health_check and
                    __import__('core.cache_freshness', fromlist=['is_fresh_dt']).is_fresh_dt(self._last_health_check, self._health_check_interval, now=current_time)):
                # 使用缓存的健康检查结果
                return self._create_cached_health_result()

            health_result = self._perform_health_check()
            self._last_health_check = current_time
            self._last_health_result = health_result
            return health_result

        except Exception as e:
            self._last_health_result = None
            self._last_health_check = None
            self.logger.error(f"健康检查异常: {self.plugin_name} - {e}")
            return HealthCheckResult(
                is_healthy=False,
                message=f"健康检查异常: {str(e)}",
                details={"error": str(e), "timestamp": datetime.now()}
            )

    def get_asset_list(self, asset_type: AssetType, market: str = None) -> List[Dict[str, Any]]:
        """获取资产列表"""
        return self._execute_with_monitoring(
            "get_asset_list",
            self._internal_get_asset_list,
            asset_type=asset_type,
            market=market
        )

    def get_kdata(self, symbol: str, freq: str = "D", start_date: str = None,
                  end_date: str = None, count: int = None) -> pd.DataFrame:
        """获取K线数据"""
        return self._execute_with_monitoring(
            "get_kdata",
            self._internal_get_kdata,
            symbol=symbol,
            freq=freq,
            start_date=start_date,
            end_date=end_date,
            count=count
        )

    def get_real_time_quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """获取实时行情"""
        return self._execute_with_monitoring(
            "get_real_time_quotes",
            self._internal_get_real_time_quotes,
            symbols=symbols
        )

    def update_config(self, config: Dict[str, Any]) -> bool:
        """更新插件配置:整批校验后原子应用,未知键/类型错拒绝不半应用"""
        try:
            _validated = {}
            for key, value in config.items():
                if not hasattr(self.config, key):
                    self.logger.error(f"未知配置键拒绝: {key}")
                    return False
                try:
                    _validated[key] = _validate_plugin_config_field(key, value)
                except ValueError as _ve:
                    self.logger.error(f"配置校验拒绝: {_ve}")
                    return False
            _endpoint_changed = any(k in _validated and getattr(self.config,k,None) != _validated[k] for k in ('api_endpoint','api_key'))
            for key, value in _validated.items():
                setattr(self.config, key, value)
            if _endpoint_changed:
                self._is_connected = False
                self._last_connection_verify_time = None
                self._connection_info = None
            self._last_health_check = None  # 配置变化失效健康缓存
            self._last_health_result = None
            self.logger.info(f"插件配置更新成功: {self.plugin_name}")
            return True
        except Exception as e:
            self.logger.error(f"插件配置更新失败: {self.plugin_name} - {e}")
            return False

    # 辅助方法
    def _execute_with_monitoring(self, method_name: str, method_func, **kwargs):
        """带监控的方法执行"""
        start_time = datetime.now()
        self._stats["total_requests"] += 1
        self._stats["last_request_time"] = start_time

        try:
            # 检查连接状态
            if not self.is_connected():
                raise RuntimeError(f"数据源未连接: {self.plugin_name}")

            # 执行方法
            result = method_func(**kwargs)

            # 数据质量验证:空/None/低质量不计成功(健康成功率不得灌水)
            _empty = result is None or (hasattr(result, '__len__') and len(result) == 0)
            _quality_ok = True
            if self.config.enable_data_validation:
                quality_score = self._validate_data_quality(result)
                _quality_ok = (not _empty) and quality_score is not None and quality_score >= self.config.min_data_quality_score
                self._update_quality_stats(quality_score, _quality_ok)
                if not _quality_ok:
                    _qs = f"{quality_score:.3f}" if quality_score is not None else "unknown"
                    self.last_quality_error = f"{method_name}:quality={_qs}<{self.config.min_data_quality_score} empty={_empty}"
            elif _empty:
                _quality_ok = False
                self.last_quality_error = f"{method_name}:empty_result"
            execution_time = (datetime.now() - start_time).total_seconds()
            if _quality_ok:
                self._stats["successful_requests"] += 1
            else:
                self._stats["degraded_requests"] = self._stats.get("degraded_requests", 0) + 1
            self._update_avg_response_time(execution_time)

            self.logger.debug(f"方法执行成功: {method_name}, 用时: {execution_time:.3f}s")

            return result

        except Exception as e:
            # 更新失败统计
            execution_time = (datetime.now() - start_time).total_seconds()
            self._stats["failed_requests"] += 1
            self._update_avg_response_time(execution_time)

            if self.config.enable_data_validation:
                self._update_quality_stats(0.0, False)

            self.logger.error(f"方法执行失败: {method_name} - {e}")
            raise

    def _validate_data_quality(self, data: Any) -> float:
        """验证数据质量"""
        try:
            if data is None:
                return 0.0

            if isinstance(data, pd.DataFrame):
                return self._validate_dataframe_quality(data)
            elif isinstance(data, list):
                return self._validate_list_quality(data)
            else:
                return None  # 未知类型质量未知

        except Exception as e:
            self.logger.warning(f"数据质量验证失败: {e}")
            return None

    def _validate_dataframe_quality(self, df: pd.DataFrame) -> float:
        """验证DataFrame质量"""
        if df.empty:
            return 0.0
        _biz={'open','high','low','close','volume','amount','price','code','symbol','stock_code','ts_code','date','datetime','timestamp','trade_date','name','sector_name','main_net_inflow','value','score','revenue','net_income','assets','liabilities'}
        if not ({str(c).lower() for c in df.columns} & _biz):
            return 0.0  # 无业务字段不给质量满分

        # 计算完整性分数
        total_cells = df.shape[0] * df.shape[1]
        null_cells = df.isnull().sum().sum()
        # Inf不算空值但非有限: 计入不完整, 整表Inf不得高质通过质量门
        _num = df.select_dtypes(include='number')
        _inf_cells = int((~_num.apply(lambda c: c.map(lambda x: x == x and abs(x) != float('inf')))).sum().sum()) if not _num.empty else 0
        completeness_score = 1.0 - ((null_cells + _inf_cells) / total_cells) if total_cells > 0 else 0.0
        completeness_score = max(0.0, completeness_score)

        # 类型一致性实测:每列非空值类型种数
        _cons = []
        for col in df.columns:
            vals = df[col].dropna()
            if len(vals):
                _cons.append(1.0 / vals.map(lambda x: type(x).__name__).nunique())
        consistency_score = sum(_cons) / len(_cons) if _cons else 0.0
        _anom = self._detect_anomalies(df)
        anomaly_score = 0.1 if _anom else (0.05 if _anom is None else 0.0)  # 检测失败未知不加满分
        quality_score = (completeness_score * 0.5 +
                         consistency_score * 0.3 +
                         (1 - anomaly_score) * 0.2)

        # 核心缺陷封顶0.79(与list路径同口径):正价/OHLC/身份跨列/未来日期/attrs降级
        if self._df_core_bad(df):
            quality_score = min(quality_score, 0.79)
        return max(0.0, min(1.0, quality_score))

    @staticmethod
    def _df_core_bad(df) -> bool:
        import math as _m
        _cols = {str(c).lower(): c for c in df.columns}
        # attrs降级/错误/歧义标记
        _attrs = getattr(df, 'attrs', {}) or {}
        try:
            from core.bool_parsing import strict_bool as _sb, is_valid_bool_value as _ivb
            for _k in ('degraded', 'partial', 'stale'):
                if _k in _attrs and _attrs[_k] is not None and (not _ivb(_attrs[_k]) or _sb(_attrs[_k])):
                    return True
            if 'complete' in _attrs and _attrs['complete'] is not None \
                    and (not _ivb(_attrs['complete']) or not _sb(_attrs['complete'])):
                return True
            if _attrs.get('error') or _attrs.get('errors'):
                return True
        except Exception:
            return True
        # 身份列逐行跨列互核(多标的合法,同行错票/空身份坏)
        _id_cols = [_cols[k] for k in ('symbol', 'code', 'stock_code', 'ts_code') if k in _cols]
        if _id_cols:
            try:
                from core.symbol_identity import identity_conflict
                for _i in range(len(df)):
                    _vals = [df[c].iloc[_i] for c in _id_cols]
                    if any(v is None or str(v).strip().lower() in ('', 'nan', 'none', '<na>') for v in _vals):
                        return True
                    if identity_conflict(_vals):
                        return True
            except Exception:
                return True
        # 价格正价有限非bool;量额非负
        _num = {}
        for _k in ('open', 'high', 'low', 'close', 'price', 'volume', 'amount'):
            if _k not in _cols:
                continue
            _ser = df[_cols[_k]]
            if str(_ser.dtype) == 'bool' or any(isinstance(v, bool) for v in _ser):
                return True
            _vals = pd.to_numeric(_ser, errors='coerce')
            if _vals.isna().any() or not _vals.map(_m.isfinite).all():
                return True
            if _k in ('volume', 'amount'):
                if (_vals < 0).any():
                    return True
            elif (_vals <= 0).any():
                return True
            _num[_k] = _vals.astype(float)
        if all(k in _num for k in ('open', 'high', 'low', 'close')):
            _o, _h, _l, _c = (_num[k] for k in ('open', 'high', 'low', 'close'))
            if ((_h < _l) | (_h < _o) | (_h < _c) | (_l > _o) | (_l > _c)).any():
                return True
        # 日期列可解析且不未来(now+5分钟/纯日期>今天)
        for _k in ('date', 'datetime', 'timestamp', 'trade_date'):
            if _k in _cols:
                _ts = pd.to_datetime(df[_cols[_k]], errors='coerce')
                from core.future_gate import axis_has_future as _ahf221
                if _ts.isna().any() or _ahf221(_ts, date_only=_k in ('date','trade_date')):
                    return True
        return False

    def _validate_list_quality(self, data: List) -> float:
        """验证列表质量:逐行校验必需字段/有限合法数值/身份全列互核。

        坏行(NaN/None/负价/错身份/垃圾行)按行降分,缺必需字段不给满分;
        旧口径只数非None行数,全坏dict列表也能拿1.0冒充高质量。
        """
        if not data:
            return 0.0
        import math as _math
        from datetime import date as _date

        _id_keys = ('code', 'symbol', 'stock_code', 'ts_code')
        _date_keys = ('date', 'datetime', 'timestamp', 'trade_date')
        _price_keys = ('open', 'high', 'low', 'close', 'price')
        _biz = set(_id_keys + _date_keys + _price_keys +
                   ('volume', 'amount', 'name', 'sector_name',
                    'main_net_inflow', 'value', 'score'))

        def _num(v):
            """有限非bool数值(可解析数值字符串);否则None。"""
            if v is None or isinstance(v, bool):
                return None
            if isinstance(v, str):
                v = v.strip().replace(',', '')
                if not v:
                    return None
            try:
                _f = float(v)
            except (TypeError, ValueError, OverflowError):
                return None
            return _f if _math.isfinite(_f) else None

        def _identity(row):
            """身份字段全列互核:裸码须一致、后缀同现须一致;返回(有身份,一致)。"""
            _bares, _suffixes, _seen = set(), set(), False
            for _k in _id_keys:
                if _k not in row:
                    continue
                _v = row.get(_k)
                if _v is None or isinstance(_v, bool):
                    return True, False
                _s = str(_v).strip().upper()
                if _s in ('', 'NAN', 'NONE', 'NAT', '<NA>'):
                    return True, False
                _seen = True
                _bare, _, _sfx = _s.partition('.')
                _bare = _bare.split('_')[0]
                if _bare.isdigit() and len(_bare) <= 6:
                    _bare = _bare.zfill(6)
                _bares.add(_bare)
                if _sfx:
                    _suffixes.add(_sfx)
            if not _seen:
                return False, False
            return True, len(_bares) == 1 and len(_suffixes) <= 1

        def _date_ok(row):
            for _k in _date_keys:
                if _k not in row:
                    continue
                _v = row.get(_k)
                # 带时刻按 now+5分钟、纯日期按>今天判未来,不截断时刻放行
                _date_only = str(_k).lower() in ('date','trade_date','report_date')
                if isinstance(_v, datetime):
                    _d = _v
                elif isinstance(_v, _date):
                    _d = _v
                elif isinstance(_v, (int, float)) and not isinstance(_v, bool):
                    # 数值时间戳须有限且落在合理区间(秒/毫秒)
                    _f = _num(_v)
                    if _f is None or _f <= 0:
                        return False
                    try:
                        _d = datetime.fromtimestamp(
                            _f / 1000 if _f > 1e11 else _f)
                    except (OverflowError, OSError, ValueError):
                        return False
                elif isinstance(_v, str) and _v.strip():
                    _s = _v.strip()
                    _d = None
                    for _fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S',
                                 '%Y-%m-%d', '%Y/%m/%d', '%Y%m%d'):
                        try:
                            _d = datetime.strptime(_s[:19], _fmt)
                            break
                        except ValueError:
                            continue
                    if _d is None:
                        return False
                    if len(_s) <= 10:
                        _d = _d.date()  # 纯日期字符串按日期口径
                else:
                    return False
                from core.future_gate import moment_is_future as _mif221
                return not _mif221(_d, date_only=_date_only)
            return False

        def _row_score(row):
            if not isinstance(row, dict):
                return 0.0  # 垃圾行/None/标量不计分
            _keys = {str(k).lower() for k in row}
            if not (_keys & _biz):
                return 0.0
            # 错误/降级回执行不冒充数据行
            try:
                from core.bool_parsing import receipt_ok as _rok
                if any(_k in row for _k in ('success', 'ok', 'error', 'errors',
                                             'error_message', 'degraded', 'partial')):
                    if row.get('error_message') or not _rok(row, payload_ok=True):
                        return 0.0
            except Exception:
                return 0.0
            _has_id, _id_ok = _identity(row)
            _has_name = any(isinstance(row.get(_k), str) and row.get(_k).strip()
                            for _k in ('name', 'sector_name'))
            _checks = []
            _core_bad = False
            if any(_k in row for _k in _price_keys):
                # 行情/K线行:身份+日期+收盘/现价必需;带OHLC任一即按K线
                # 期望集(OHLC+volume)计完整性,缺字段降分不给满分
                _checks.append(_has_id and _id_ok)
                _checks.append(_date_ok(row))
                _core_bad = not (_has_id and _id_ok and _checks[-1])
                if any(_k in row for _k in ('open', 'high', 'low')):
                    for _k in ('open', 'high', 'low', 'close', 'volume'):
                        _v = _num(row.get(_k)) if _k in row else None
                        _ok = _v is not None and (_v >= 0 if _k == 'volume' else _v > 0)
                        _checks.append(_ok)
                        if not _ok and (_k != 'volume' or _k in row):
                            _core_bad = True  # OHLC缺失/无效核心缺陷封顶
                else:
                    _v = _num(row.get('close', row.get('price')))
                    _checks.append(_v is not None and _v > 0)
                    _core_bad = _core_bad or not _checks[-1]
                # 其余已出现数值字段逐个验合法(负量/NaN/None均降分)
                for _k in ('price', 'amount'):
                    if _k in row and not (_k == 'price' and 'close' not in row
                                          and not any(x in row for x in ('open', 'high', 'low'))):
                        _v = _num(row.get(_k))
                        _ok = _v is not None and (_v >= 0 if _k == 'amount' else _v > 0)
                        _checks.append(_ok)
                        _core_bad = _core_bad or not _ok
                if 'volume' in row and not any(_k in row for _k in ('open', 'high', 'low')):
                    _v = _num(row.get('volume'))
                    _checks.append(_v is not None and _v >= 0)
                    _core_bad = _core_bad or not _checks[-1]
                _ohlc = [_num(row.get(_k)) for _k in ('open', 'high', 'low', 'close')]
                if all(_v is not None and _v > 0 for _v in _ohlc):
                    _o, _h, _l, _c = _ohlc
                    _checks.append(_h >= max(_o, _c) and _l <= min(_o, _c) and _h >= _l)
                    _core_bad = _core_bad or not _checks[-1]
            elif any(_k in row for _k in ('main_net_inflow', 'value', 'score')):
                # 资金流/指标行:身份或名称 + 有限数值 + 日期必需
                _checks.append((_has_id and _id_ok) or _has_name)
                if _has_id:
                    _checks.append(_id_ok)
                for _k in ('main_net_inflow', 'value', 'score'):
                    if _k in row:
                        _ok = _num(row.get(_k)) is not None
                        _checks.append(_ok)
                        _core_bad = _core_bad or not _ok
                _checks.append(_date_ok(row))
            else:
                # 资产/信息行:身份+名称必需,只有代码不给满分
                _checks.append(_has_id and _id_ok)
                _core_bad = not _checks[-1]
                _checks.append(_has_name)
                if any(_k in row for _k in _date_keys):
                    _checks.append(_date_ok(row))
            _score = sum(1 for _c in _checks if _c) / len(_checks) if _checks else 0.0
            # 核心缺陷行封顶0.79:单行不得靠其余字段凑过0.8质量门
            return min(_score, 0.79) if _core_bad else _score

        return sum(_row_score(_r) for _r in data) / len(data)

    def _detect_anomalies(self, df: pd.DataFrame) -> bool:
        """简单的异常检测"""
        if not self.config.enable_anomaly_detection:
            return None  # 未检测=未知,不冒充无异常

        try:
            # 检查数值列的异常值
            numeric_columns = df.select_dtypes(include=['number']).columns
            for col in numeric_columns:
                Q1 = df[col].quantile(0.25)
                Q3 = df[col].quantile(0.75)
                IQR = Q3 - Q1
                lower_bound = Q1 - 1.5 * IQR
                upper_bound = Q3 + 1.5 * IQR

                outliers = df[(df[col] < lower_bound) | (df[col] > upper_bound)]
                if len(outliers) > 0.1 * len(df):  # 超过10%的异常值
                    return True

            return False

        except Exception:
            return None

    def _update_quality_stats(self, quality_score: float, success: bool) -> None:
        """更新质量统计;quality_score=None为未知,不进均值"""
        if quality_score is None:
            self._quality_stats["validation_failures"] += 1
            return
        if success:
            alpha = 0.1
            prev = self._quality_stats["avg_quality_score"]
            self._quality_stats["avg_quality_score"] = (
                quality_score if prev is None
                else alpha * quality_score + (1 - alpha) * prev
            )
            self._quality_stats["quality_samples"] = self._quality_stats.get("quality_samples", 0) + 1
        else:
            self._quality_stats["validation_failures"] += 1

        if quality_score < self.config.min_data_quality_score:
            self._quality_stats["anomaly_count"] += 1

    def _update_avg_response_time(self, response_time: float) -> None:
        """更新平均响应时间"""
        if self._stats["total_requests"] == 1:
            self._stats["avg_response_time"] = response_time
        else:
            # 使用指数移动平均
            alpha = 0.1
            self._stats["avg_response_time"] = (
                alpha * response_time + (1 - alpha) * self._stats["avg_response_time"]
            )

    def _create_connection_info(self) -> ConnectionInfo:
        """创建连接信息"""
        return ConnectionInfo(
            is_connected=self._is_connected,
            connection_time=self._last_connection_time,
            last_activity=getattr(self, '_last_activity', None),
            connection_params={
                'endpoint': self.config.api_endpoint,
                'plugin_id': self.plugin_id,
                'plugin_name': self.plugin_name,
                'config': self.get_default_config()
            }
        )

    def _perform_health_check(self) -> HealthCheckResult:
        """执行健康检查"""
        health_issues = []

        try:
            # 检查连接状态
            if not self.is_connected():
                health_issues.append("数据源未连接")

            # 检查最近请求成功率
            if self._stats["total_requests"] > 10:
                success_rate = self._stats["successful_requests"] / self._stats["total_requests"]
                if success_rate < 0.8:
                    health_issues.append(f"成功率过低: {success_rate:.2%}")

            # 检查平均响应时间
            if self._stats["avg_response_time"] > self.config.timeout * 0.8:
                health_issues.append(f"响应时间过长: {self._stats['avg_response_time']:.2f}s")

            # 检查数据质量
            _qs = self._quality_stats["avg_quality_score"]
            if _qs is not None and _qs < self.config.min_data_quality_score:
                health_issues.append(f"数据质量不达标: {self._quality_stats['avg_quality_score']:.2f}")

            is_healthy = len(health_issues) == 0
            message = "健康" if is_healthy else f"发现问题: {', '.join(health_issues)}"

            return HealthCheckResult(
                is_healthy=is_healthy,
                message=message,
                details={
                    "connection_status": bool(self.is_connected()),
                    "stats": self._stats.copy(),
                    "quality_stats": self._quality_stats.copy(),
                    "issues": health_issues,
                    "check_time": datetime.now()
                }
            )

        except Exception as e:
            return HealthCheckResult(
                is_healthy=False,
                message=f"健康检查执行失败: {str(e)}",
                details={"error": str(e)}
            )

    def _create_cached_health_result(self) -> HealthCheckResult:
        """创建缓存的健康检查结果:回读上次实测结论,不以连接标志冒充健康"""
        last = getattr(self, "_last_health_result", None)
        _conn = self.is_connected()
        return HealthCheckResult(
            is_healthy=bool(last.is_healthy) and _conn is True if last is not None else False,
            message=(last.message + " (缓存)") if last is not None else "未实测,无缓存健康结论",
            details={
                "cached": True,
                "connection_status": self.is_connected(),
                "last_check": self._last_health_check
            }
        )

    # 统计信息相关方法
    def get_stats(self) -> Dict[str, Any]:
        """获取插件统计信息"""
        return {
            "performance": __import__("copy").deepcopy(self._stats),
            "quality": __import__("copy").deepcopy(self._quality_stats),
            "connection": {
                "is_connected": self.is_connected(),
                "last_connection_time": self._last_connection_time
            },
            "config": self.get_default_config()
        }

    def reset_stats(self) -> None:
        """重置统计信息"""
        self._stats = {
            "total_requests": 0,
            "successful_requests": 0,
            "failed_requests": 0,
            "avg_response_time": 0.0,
            "last_request_time": None
        }

        self._quality_stats = {
            "avg_quality_score": None,  # 未实测不假设满分
            "quality_samples": 0,
            "anomaly_count": 0,
            "validation_failures": 0
        }

        self.logger.info(f"插件统计信息已重置: {self.plugin_name}")


class PluginValidationError(Exception):
    """插件验证错误"""
    pass


class PluginConnectionError(Exception):
    """插件连接错误"""
    pass


class PluginDataQualityError(Exception):
    """插件数据质量错误"""
    pass
