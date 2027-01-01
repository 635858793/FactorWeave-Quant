"""
AI 选股模型训练数据收集器

提供自动化的训练数据收集、预处理和管理功能
"""

from loguru import logger
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime, timedelta
from dataclasses import dataclass, field
import pandas as pd
import numpy as np
from pathlib import Path
import json
import asyncio
from concurrent.futures import ThreadPoolExecutor

from ..containers import ServiceContainer, get_service_container
from ..events import EventBus, get_event_bus
from .unified_data_manager import UnifiedDataManager
from .enhanced_indicator_service import EnhancedIndicatorService
from ..plugin_types import AssetType


@dataclass
class TrainingDataSample:
    """训练数据样本"""
    stock_code: str
    stock_name: str
    features: Dict[str, float]
    label: float  # 0 或 1，表示是否应该买入
    timestamp: datetime
    return_5d: float  # 5日收益率
    return_20d: float  # 20日收益率
    market_cap: float
    pe_ratio: float
    pb_ratio: float
    roe: float
    label_end_timestamp: Optional[datetime] = None  # 标签窗末端,日期切分purge用
    fundamental_as_of: Optional[datetime] = None  # 基本面时点;None=未知(不用当前快照回填)
    fundamental_status: str = 'unknown_not_point_in_time'


@dataclass
class TrainingDataset:
    """训练数据集"""
    dataset_id: str
    name: str
    samples: List[TrainingDataSample]
    created_at: datetime
    updated_at: datetime
    feature_columns: List[str]
    label_column: str = "label"
    metadata: Dict[str, Any] = field(default_factory=dict)
    persisted: bool = False  # 落盘回读确认后才True,不冒充已保存


class TrainingDataCollector:
    """训练数据收集器
    
    负责收集、预处理和管理训练数据
    """
    
    def __init__(
        self,
        service_container: Optional[ServiceContainer] = None,
        event_bus: Optional[EventBus] = None
    ):
        """初始化训练数据收集器
        
        Args:
            service_container: 服务容器
            event_bus: 事件总线
        """
        self._container = service_container or get_service_container()
        if not self._container:
            raise ValueError("无法获取服务容器，请确保服务容器已初始化")
        
        # HVD-241-P1-B: event_bus or → is not None (EventBus __len__ falsy 陷阱, R240-P0-007)
        self._event_bus = event_bus if event_bus is not None else get_event_bus()
        
        # 解析核心依赖服务
        self._data_manager = self._container.resolve(UnifiedDataManager)
        self._indicator_service = self._container.resolve(EnhancedIndicatorService)
        
        # 线程池用于异步数据收集
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="Data_Collector")
        
        # 数据存储路径
        self._data_storage_path = Path("data/training_data")
        self._data_storage_path.mkdir(parents=True, exist_ok=True)
        
        # 缓存
        self._dataset_cache: Dict[str, TrainingDataset] = {}
        self._cache_ttl = timedelta(hours=1)
        
        logger.info("训练数据收集器初始化完成")
    
    async def collect_training_data(
        self,
        stock_codes: List[str],
        lookback_days: int = 252,
        min_return: float = 0.05,
        max_return: float = 0.30,
        max_samples: int = 100000,
        batch_size: int = 50
    ) -> TrainingDataset:
        """收集训练数据
        
        Args:
            stock_codes: 股票代码列表
            lookback_days: 回溯天数（默认252天，约1年）
            min_return: 最小收益率阈值（用于标记正样本）
            max_return: 最大收益率阈值（用于标记正样本）
            max_samples: 最大样本数量上限（默认10000），防止无界增长
            batch_size: 每批处理的股票数量（默认50）
            
        Returns:
            训练数据集
        """
        import uuid
        dataset_id = str(uuid.uuid4())
        
        logger.info(f"开始收集训练数据: {len(stock_codes)} 只股票，回溯 {lookback_days} 天, max_samples={max_samples}, batch_size={batch_size}")
        
        samples = []
        feature_columns = set()
        
        # 分批处理，防止单次 asyncio.gather 创建过多协程耗尽资源
        for batch_start in range(0, len(stock_codes), batch_size):
            if len(samples) >= max_samples:
                logger.warning(f"已达到最大样本数上限 {max_samples}，停止收集")
                break
            
            batch = stock_codes[batch_start:batch_start + batch_size]
            
            tasks = []
            for stock_code in batch:
                task = self._collect_stock_data(stock_code, lookback_days, min_return, max_return)
                tasks.append(task)
            
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            for result in results:
                if len(samples) >= max_samples:
                    break
                if isinstance(result, Exception):
                    logger.warning(f"收集股票数据失败: {result}")
                    continue
                if result:
                    samples.append(result)
                    feature_columns.update(result.features.keys())
        
        actual_stocks = batch_start + len(batch) if batch_start < len(stock_codes) else len(stock_codes)
        if len(samples) >= max_samples and len(stock_codes) > max_samples:
            logger.warning(
                f"样本数已达上限: 已收集 {len(samples)}/{max_samples} 个样本，"
                f"已处理 {actual_stocks}/{len(stock_codes)} 只股票，剩余股票已跳过"
            )
        
        # 创建数据集
        dataset = TrainingDataset(
            dataset_id=dataset_id,
            name=f"训练数据集_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            samples=samples,
            created_at=datetime.now(),
            updated_at=datetime.now(),
            feature_columns=list(feature_columns)
        )
        
        # 保存到磁盘(回读确认),缓存存副本防调用方毒化
        dataset.persisted = await self._save_dataset(dataset)
        import copy as _c
        self._dataset_cache[dataset_id] = (_c.deepcopy(dataset), datetime.now())
        while len(self._dataset_cache) > 8: self._dataset_cache.pop(next(iter(self._dataset_cache)))
        if not dataset.persisted:
            logger.error("训练数据落盘失败,数据集未持久化(persisted=False)")
        logger.info(f"训练数据收集完成: {len(samples)} 个样本，{len(feature_columns)} 个特征, persisted={dataset.persisted}")
        
        return dataset
    
    async def _collect_stock_data(
        self,
        stock_code: str,
        lookback_days: int,
        min_return: float,
        max_return: float
    ) -> Optional[TrainingDataSample]:
        """收集单只股票的数据
        
        Args:
            stock_code: 股票代码
            lookback_days: 回溯天数
            min_return: 最小收益率阈值
            max_return: 最大收益率阈值
            
        Returns:
            训练数据样本
        """
        try:
            # 获取股票名称
            stock_name = await self._get_stock_name(stock_code)
            
            # 获取价格数据
            data_request = {
                "symbol": stock_code,
                "asset_type": AssetType.STOCK_A,
                "data_type": "kdata",
                "period": "D",
                "time_range": lookback_days
            }
            
            price_data = await self._data_manager.get_data_async(**data_request)
            fundamental_data = await self._get_fundamental_data(stock_code)
            return await self._build_sample(
                stock_code, stock_name, price_data, min_return, fundamental_data)

        except Exception as e:
            logger.warning(f"收集股票 {stock_code} 数据失败: {e}")
            return None

    async def _build_sample(self, stock_code, stock_name, price_data,
                            min_return, fundamental_data):
        """由截至标签窗口末端的K线构建单时点样本;特征只用样本时点(t-20)及以前。"""
        if price_data is None or price_data.empty or len(price_data) < 81:
            return None
        # 身份全列互核:任一行错symbol整样本拒绝
        from core.symbol_identity import symbols_match as _sm
        for _col in ('symbol', 'code', 'stock_code', 'ts_code', 'ticker'):
            if _col in price_data.columns:
                if any(not _sm(v, stock_code) for v in price_data[_col]):
                    logger.warning(f"训练样本身份列{_col}与{stock_code}不一致,拒绝串号样本")
                    return None
        # 日期轴:严格递增、无重复、无未来、无NaT;日期别名列与索引互核
        try:
            _idx = pd.DatetimeIndex(pd.to_datetime(price_data.index, errors='raise'))
        except Exception:
            return None
        if _idx.isna().any() or _idx.has_duplicates or not _idx.is_monotonic_increasing:
            return None
        if len(_idx) > 1 and not (_idx[1:] > _idx[:-1]).all():
            return None
        _today = pd.Timestamp.now(tz=_idx.tz).normalize() if _idx.tz is not None else pd.Timestamp.now().normalize()
        if _idx.max().normalize() > _today:
            logger.warning(f"训练样本含未来bar {_idx.max()},拒绝")
            return None
        for _dcol in ('date', 'datetime', 'trade_date', 'timestamp'):
            if _dcol in price_data.columns:
                try:
                    _dv = pd.DatetimeIndex(pd.to_datetime(price_data[_dcol], errors='raise'))
                except Exception:
                    return None
                if len(_dv) != len(_idx) or (_dv.normalize() != _idx.normalize()).any():
                    logger.warning(f"训练样本日期列{_dcol}与索引不一致,拒绝")
                    return None
        # close 有限非bool正数(全行)
        if 'close' not in price_data.columns:
            return None
        _close_raw = price_data['close']
        if _close_raw.dtype == bool or any(isinstance(v, bool) for v in _close_raw):
            return None
        _close = pd.to_numeric(_close_raw, errors='coerce')
        if _close.isna().any() or not np.isfinite(_close.to_numpy(dtype=float)).all() or (_close <= 0).any():
            return None
        price_data = price_data.assign(close=_close)
        returns_5d = price_data['close'].pct_change(5)
        _base = price_data['close'].iloc[-21]
        if not _base or pd.isna(_base):
            return None
        current_return_20d = price_data['close'].iloc[-1] / _base - 1
        # 单调标签:大涨不得标不买;中间带噪声样本剔除不混入负类
        if current_return_20d >= min_return:
            label = 1.0
        elif current_return_20d <= -min_return:
            label = 0.0
        else:
            return None
        if not hasattr(price_data.index[-21], 'to_pydatetime'):
            return None  # 无日期轴不得以now冒充样本时点
        features = await self._calculate_features(price_data.iloc[:-20])
        if not features:
            return None  # 无特征样本不得入训练集冒充可用
        # 基本面 point-in-time:仅 as_of<=样本时点且身份一致才用;
        # 当前快照(无时点/时点在样本后)置未知NaN披露,严禁未来泄漏回填
        _sample_ts = price_data.index[-21]
        _fund = fundamental_data or {}
        _as_of = None
        for _k in ('as_of', 'asof', 'report_date', 'ann_date', 'date', 'timestamp'):
            if _fund.get(_k) is not None:
                try:
                    _as_of = pd.to_datetime(_fund[_k])
                except Exception:
                    _as_of = None
                break
        _fund_ok = False
        if _as_of is not None and not pd.isna(_as_of):
            try:
                _fund_ok = pd.Timestamp(_as_of).normalize() <= pd.Timestamp(_sample_ts).normalize()
            except Exception:
                _fund_ok = False
        for _k in ('symbol', 'code', 'stock_code', 'ts_code'):
            if _fund.get(_k) is not None and not _sm(_fund[_k], stock_code):
                _fund_ok = False
        if not _fund_ok:
            _fund = {}
            _as_of = None
        fundamental_data = _fund
        return TrainingDataSample(
            stock_code=stock_code,
            stock_name=stock_name,
            features=features,
            label=label,
            timestamp=(price_data.index[-21].to_pydatetime() if hasattr(price_data.index[-21], 'to_pydatetime') else None),
            return_5d=float(returns_5d.iloc[-21]) if len(returns_5d) >= 21 and pd.notna(returns_5d.iloc[-21]) else float('nan'),
            return_20d=float(current_return_20d),
            market_cap=(float(fundamental_data['market_cap']) if fundamental_data.get('market_cap') is not None else float('nan')),
            pe_ratio=(float(fundamental_data['pe_ratio']) if fundamental_data.get('pe_ratio') is not None else float('nan')),
            pb_ratio=(float(fundamental_data['pb_ratio']) if fundamental_data.get('pb_ratio') is not None else float('nan')),
            roe=(float(fundamental_data['roe']) if fundamental_data.get('roe') is not None else float('nan')),
            label_end_timestamp=(price_data.index[-1].to_pydatetime() if hasattr(price_data.index[-1], 'to_pydatetime') else None),
            fundamental_as_of=(_as_of.to_pydatetime() if _as_of is not None and hasattr(_as_of, 'to_pydatetime') else None),
            fundamental_status=('point_in_time' if _fund_ok else 'unknown_not_point_in_time')
        )

    async def collect_panel_samples(self, stock_code: str, lookback_days: int = 504,
                                    min_return: float = 0.05, stride: int = 20,
                                    max_points: int = 24) -> List[TrainingDataSample]:
        """面板化收集:单股多时点样本。

        stride默认20=标签窗长度,相邻样本标签窗不重叠,避免随机切分下
        标签泄漏;stride<20时标签窗重叠,调用方须用purge/embargo切分。
        历史时点基本面为当前快照不可回填,置0未知不冒充当时值。
        """
        if stride < 1 or max_points < 1:
            raise ValueError("stride/max_points必须>=1")
        stock_name = await self._get_stock_name(stock_code)
        price_data = await self._data_manager.get_data_async(
            symbol=stock_code, asset_type=AssetType.STOCK_A,
            data_type="kdata", period="D", time_range=lookback_days)
        if price_data is None or price_data.empty or len(price_data) < 81:
            return []
        samples = []
        offset = 0
        while len(samples) < max_points:
            end = len(price_data) - offset
            if end < 81:
                break
            sliced = price_data.iloc[:end]
            # 仅最新时点可用当前基本面快照存档,历史时点置未知
            fundamental = await self._get_fundamental_data(stock_code) if offset == 0 else {}
            sample = await self._build_sample(
                stock_code, stock_name, sliced, min_return, fundamental)
            if sample is not None:
                samples.append(sample)
            offset += stride
        samples.sort(key=lambda x: x.timestamp)
        return samples

    async def collect_panel_dataset(self, stock_codes, lookback_days=504,
                                    min_return=0.05, stride=20, max_points=24,
                                    max_samples=100000, batch_size=50):
        """多股面板数据集:每股多时点,供日期切分时序评估。"""
        import uuid
        samples=[]; feature_columns=set()
        for i in range(0,len(stock_codes),batch_size):
            if len(samples)>=max_samples: break
            batch=stock_codes[i:i+batch_size]
            results=await asyncio.gather(*[self.collect_panel_samples(c,lookback_days,min_return,stride,max_points) for c in batch],return_exceptions=True)
            for r in results:
                if isinstance(r,Exception):
                    logger.warning(f"面板收集失败: {r}"); continue
                for sample in r:
                    if len(samples)>=max_samples: break
                    samples.append(sample); feature_columns.update(sample.features.keys())
        samples.sort(key=lambda x:x.timestamp)
        dataset=TrainingDataset(dataset_id=str(uuid.uuid4()),
            name=f"面板训练数据集_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
            samples=samples,created_at=datetime.now(),updated_at=datetime.now(),
            feature_columns=sorted(feature_columns),
            metadata={'basis':'panel_multi_date','stride':stride,'label_horizon_bars':20})
        dataset.persisted = await self._save_dataset(dataset)
        import copy as _c
        self._dataset_cache[dataset.dataset_id]=(_c.deepcopy(dataset), datetime.now())
        while len(self._dataset_cache) > 8: self._dataset_cache.pop(next(iter(self._dataset_cache)))
        logger.info(f"面板训练数据收集完成: {len(samples)} 样本, persisted={dataset.persisted}")
        return dataset

    async def _calculate_features(self, price_data: pd.DataFrame) -> Dict[str, float]:
        """计算技术指标特征（统一特征库入口，勿再内嵌实现）"""
        try:
            from core.services.feature_engineering import FeatureEngineer
            return FeatureEngineer().latest_feature_dict(price_data)
        except Exception as e:
            logger.warning(f"计算特征失败: {e}")
            return {}

    def _calculate_rsi(self, prices: pd.Series, period: int = 14) -> pd.Series:
        """RSI via single Wilder source (warmup NaN, flat 50)."""
        from core.indicators.indicators_algorithm import calc_rsi
        return calc_rsi(prices.astype('float64'), n=period)

    async def _get_stock_name(self, stock_code: str) -> str:
        """获取股票名称"""
        try:
            stock_info = await self._data_manager.get_stock_info(stock_code)
            if stock_info:
                return stock_info.get('name', stock_code)
            return stock_code
        except Exception:
            return stock_code
    
    async def _get_fundamental_data(self, stock_code: str) -> Dict[str, float]:
        """获取基本面数据"""
        try:
            fundamental_data = await self._data_manager.get_fundamental_data(stock_code)
            if fundamental_data:
                # 缺失字段不填0冒充真实基本面, 只返真有字段
                out = {}
                for _k in ('as_of', 'report_date', 'ann_date', 'symbol', 'code', 'stock_code', 'ts_code'):
                    if fundamental_data.get(_k) is not None:
                        out[_k] = fundamental_data[_k]
                for _k in ('market_cap', 'pe_ratio', 'pb_ratio', 'roe'):
                    _v = fundamental_data.get(_k)
                    if _v is None:
                        continue
                    if isinstance(_v, bool):
                        continue
                    try:
                        _f = float(_v)
                    except (TypeError, ValueError):
                        continue
                    if _f == _f and abs(_f) != float('inf'):
                        out[_k] = _f
                return out
            return {}
        except Exception as e:
            self.last_fundamental_error = str(e)
            return {}
    
    async def _save_dataset(self, dataset: TrainingDataset) -> bool:
        """保存数据集到磁盘（分块写入，降低内存峰值）"""
        try:
            samples = dataset.samples
            total_samples = len(samples)
            chunk_size = 5000

            file_path = self._data_storage_path / f"{dataset.dataset_id}.csv"

            all_feature_keys = set()
            for sample in samples:
                all_feature_keys.update(sample.features.keys())

            base_columns = [
                'stock_code', 'stock_name', 'label', 'timestamp', 'label_end_timestamp',
                'return_5d', 'return_20d', 'market_cap', 'pe_ratio',
                'pb_ratio', 'roe'
            ]
            feature_columns_sorted = sorted(all_feature_keys)
            all_columns = base_columns + feature_columns_sorted

            if total_samples == 0:
                # 空集也写空CSV(仅表头),load不因文件缺失返None与完成矛盾
                pd.DataFrame(columns=all_columns).to_csv(file_path, index=False, encoding='utf-8-sig')
            for chunk_start in range(0, total_samples, chunk_size):
                chunk_end = min(chunk_start + chunk_size, total_samples)
                data_rows = []

                for sample in samples[chunk_start:chunk_end]:
                    row = {
                        'stock_code': sample.stock_code,
                        'stock_name': sample.stock_name,
                        'label': sample.label,
                        'timestamp': sample.timestamp.isoformat(),
                        'label_end_timestamp': sample.label_end_timestamp.isoformat() if sample.label_end_timestamp else None,
                        'return_5d': sample.return_5d,
                        'return_20d': sample.return_20d,
                        'market_cap': sample.market_cap,
                        'pe_ratio': sample.pe_ratio,
                        'pb_ratio': sample.pb_ratio,
                        'roe': sample.roe
                    }
                    row.update(sample.features)
                    data_rows.append(row)

                df_chunk = pd.DataFrame(data_rows, columns=all_columns)

                if chunk_start == 0:
                    df_chunk.to_csv(file_path, index=False, encoding='utf-8-sig', mode='w')
                else:
                    df_chunk.to_csv(file_path, index=False, encoding='utf-8-sig', mode='a', header=False)

            # 保存元数据
            metadata = {
                'dataset_id': dataset.dataset_id,
                'name': dataset.name,
                'created_at': dataset.created_at.isoformat(),
                'updated_at': dataset.updated_at.isoformat(),
                'feature_columns': dataset.feature_columns,
                'label_column': dataset.label_column,
                'num_samples': total_samples,
                'metadata': dataset.metadata
            }

            metadata_path = self._data_storage_path / f"{dataset.dataset_id}_metadata.json"
            with open(metadata_path, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, ensure_ascii=False, indent=2)

            # 回读校验:文件与元数据均在才算落盘
            if not (file_path.exists() and metadata_path.exists()):
                logger.error(f"数据集落盘回读缺失: {file_path}")
                return False
            logger.info(f"数据集已保存: {file_path} ({total_samples} 个样本, {len(feature_columns_sorted)} 个特征列)")
            return True

        except Exception as e:
            logger.error(f"保存数据集失败: {e}")
            self.last_save_error = str(e)
            return False
    
    async def load_dataset(self, dataset_id: str) -> Optional[TrainingDataset]:
        """加载数据集
        
        Args:
            dataset_id: 数据集ID
            
        Returns:
            训练数据集
        """
        # 检查缓存(TTL过期不冒充新鲜,存/返深拷贝)
        _entry = self._dataset_cache.get(dataset_id)
        if _entry is not None:
            _ds, _at = _entry if isinstance(_entry, tuple) else (_entry, None)
            if _at is not None and __import__('core.cache_freshness',fromlist=['is_fresh_dt']).is_fresh_dt(_at, self._cache_ttl):
                return __import__('copy').deepcopy(_ds)
            del self._dataset_cache[dataset_id]
        
        try:
            # 加载元数据
            metadata_path = self._data_storage_path / f"{dataset_id}_metadata.json"
            if not metadata_path.exists():
                logger.warning(f"数据集元数据不存在: {dataset_id}")
                return None
            
            with open(metadata_path, 'r', encoding='utf-8') as f:
                metadata = json.load(f)
            
            # 加载数据
            file_path = self._data_storage_path / f"{dataset_id}.csv"
            if not file_path.exists():
                logger.warning(f"数据集文件不存在: {dataset_id}")
                return None
            
            df = await asyncio.to_thread(pd.read_csv, file_path, encoding='utf-8-sig')  # 迭代129
            
            # 转换为样本（使用to_dict('records')替代iterrows()，性能提升2-3倍）
            samples = []
            for row_dict in df.to_dict('records'):
                features = {col: row_dict[col] for col in metadata['feature_columns'] if col in row_dict}
                sample = TrainingDataSample(
                    stock_code=row_dict['stock_code'],
                    stock_name=row_dict['stock_name'],
                    features=features,
                    label=row_dict['label'],
                    timestamp=datetime.fromisoformat(row_dict['timestamp']),
                    label_end_timestamp=(datetime.fromisoformat(row_dict['label_end_timestamp']) if row_dict.get('label_end_timestamp') and str(row_dict['label_end_timestamp'])!='nan' else None),
                    return_5d=row_dict['return_5d'],
                    return_20d=row_dict['return_20d'],
                    market_cap=row_dict['market_cap'],
                    pe_ratio=row_dict['pe_ratio'],
                    pb_ratio=row_dict['pb_ratio'],
                    roe=row_dict['roe']
                )
                samples.append(sample)
            
            # 创建数据集
            dataset = TrainingDataset(
                dataset_id=metadata['dataset_id'],
                name=metadata['name'],
                samples=samples,
                created_at=datetime.fromisoformat(metadata['created_at']),
                updated_at=datetime.fromisoformat(metadata['updated_at']),
                feature_columns=metadata['feature_columns'],
                label_column=metadata['label_column'],
                metadata=metadata.get('metadata', {})
            )
            
            dataset.persisted = True
            import copy as _c
            self._dataset_cache[dataset_id] = (_c.deepcopy(dataset), datetime.now())
            while len(self._dataset_cache) > 8: self._dataset_cache.pop(next(iter(self._dataset_cache)))
            logger.info(f"数据集已加载: {len(samples)} 个样本")
            
            return dataset
            
        except Exception as e:
            logger.error(f"加载数据集失败: {e}")
            return None
    
    def dataset_to_dataframe(self, dataset: TrainingDataset) -> Tuple[pd.DataFrame, pd.Series]:
        """将数据集转换为 DataFrame
        
        Args:
            dataset: 训练数据集
            
        Returns:
            (特征DataFrame, 标签Series)
        """
        data_rows = []
        labels = []
        
        for sample in dataset.samples:
            row = sample.features.copy()
            data_rows.append(row)
            labels.append(sample.label)
        
        X = pd.DataFrame(data_rows)
        y = pd.Series(labels)
        
        return X, y
    
    def get_dataset_statistics(self, dataset: TrainingDataset) -> Dict[str, Any]:
        """获取数据集统计信息
        
        Args:
            dataset: 训练数据集
            
        Returns:
            统计信息字典
        """
        labels = [sample.label for sample in dataset.samples]
        
        positive_count = sum(1 for label in labels if label == 1.0)
        negative_count = sum(1 for label in labels if label == 0.0)
        
        return {
            'total_samples': len(dataset.samples),
            'positive_samples': positive_count,
            'negative_samples': negative_count,
            'positive_ratio': positive_count / len(labels) if labels else 0.0,
            'negative_ratio': negative_count / len(labels) if labels else 0.0,
            'feature_count': len(dataset.feature_columns),
            'created_at': dataset.created_at.isoformat(),
            'updated_at': dataset.updated_at.isoformat()
        }
    
    def shutdown(self):
        """关闭数据收集器"""
        if self._executor:
            self._executor.shutdown(wait=True)
        logger.info("训练数据收集器已关闭")


# 便捷函数
def get_training_data_collector() -> Optional[TrainingDataCollector]:
    """获取训练数据收集器实例"""
    try:
        container = get_service_container()
        if container and container.is_registered(TrainingDataCollector):
            return container.resolve(TrainingDataCollector)
        return None
    except Exception as e:
        logger.error(f"获取训练数据收集器失败: {e}")
        return None
